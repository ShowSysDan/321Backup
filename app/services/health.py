"""
Drive health (SMART): read each SSD's own health report, keep a small history,
warn early, and estimate how long the drive will last.

Where the data comes from. The privileged helper's read-only ``smart <disk>`` verb runs
``smartctl -x -j -d sat <disk>`` (SAT passthrough through the dock's USB bridge;
without ``-d`` when that fails) and prints smartctl's JSON. The sim backend returns a
fixture (app/services/drives/smart_fixtures/) per simulated drive. ``parse()`` turns
that JSON into a flat summary; anything a drive does not report is None, which the UI
shows as "not reported" — a missing value is never an error.

When it is read (``request()``):
  * insert   — a registered drive whose identity was confirmed came into the dock
               (never automatically for blank, foreign or unrecognised devices);
  * after_sync — every sync job that used the drive has ended;
  * daily    — SMART_DAILY_TIME, for every registered drive in the dock;
  * manual   — "Read SMART now" (any dock disk; only registered drives are stored).
Automatic reads run on the scheduler's thread pool (scheduler.schedule_once), never
in the dock poll or the job worker, so a slow bridge never delays a poll or a copy.

Reads and copies. A SMART read is a handful of non-data ATA commands (IDENTIFY,
SMART READ DATA, READ LOG EXT) and takes about a second; it never mounts anything and
never takes drive_manager's lock or a job slot. SATA itself handles them fine during
I/O, but the USB-SATA bridge is the weak link: some bridges reset when passthrough
commands arrive under heavy load, and a bridge reset in the middle of a copy would
fail the sync. A reading taken during a copy is also worth nothing, because one is
taken right after it. So a drive that a job is RUNNING on (or that is mounted) is not
read: automatic reads skip it (the after-sync read follows; a daily read retries
every 30 minutes, up to 6 times) and a manual read is refused with a clear message.
A queued job is not waited for: the read takes a second, and the job's first step
(the mount) does not depend on it. The helper verb takes the helper lock only for
its checks (at most 3 s wait) and releases it before smartctl runs, so a mount or
unmount of a drive is never held up by a SMART read.

What is analysed (``analyze()``; levels "error" > "warning" > "info"):
  * smartctl's overall verdict FAILED, or an attribute FAILING_NOW → error, Kuma DOWN,
    banner, the drive is excluded from "Which drive do I take?" ("replace this drive");
  * a failed self-test → error;
  * pending sectors > 0 → error; uncorrectable errors rising → error;
  * reallocated sectors, used reserve blocks, program/erase failures and runtime bad
    blocks rising → warning (any reallocated or uncorrectable at all → warning);
  * UDMA CRC errors rising → warning about the dock bay / connector (a link problem,
    not the SSD);
  * unsafe shutdowns / POR recovery rising → a WARNING event every time; it counts
    against the verdict only when it matches an early removal (the drive was pulled
    while IN USE): an idle SSD pulled from the dock can count one too, harmlessly;
  * temperature above SMART_TEMP_WARN_C → warning;
  * wear >= SMART_WEAR_WARN_PCT → warning, >= 95 % → error.
"Rising" for the verdict means: more than in the latest reading at least
RECENT_DAYS old, so a warning stays visible for a week. Events (syslog, the event
feed) compare with the previous reading, so each change is reported once.

Forecast (``forecast()``): least-squares lines through wear % and bytes written over
time, from at least two readings spanning at least FORECAST_MIN_DAYS days; the date
wear reaches 100 % and the date the rated endurance (SMART_RATED_TBW, else the
model table) is used up, shown as "about N years left".

Retention (``trim_snapshots()``, in the daily trim task): every reading for
KEEP_ALL_DAYS days, then one per drive per day up to KEEP_DAILY_DAYS (2 years), then
one per drive per month. The compressed report is kept only for KEEP_RAW_DAYS (and
always for each drive's newest reading).

Module state (busy set, rate limits, cached device reads) relies on gunicorn running
ONE worker, like the job runner.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

TRIGGERS = ("insert", "after_sync", "daily", "manual")
RECENT_DAYS = 7                 # a rise stays in the verdict this long
FORECAST_MIN_DAYS = 7           # history needed for a forecast
FORECAST_MAX_YEARS = 50         # beyond this: "more than 50 years"
WEAR_TRUST_DAYS = 90            # a single 1 % wear step is extrapolated only over this much history
WEAR_ERROR_PCT = 95
KEEP_ALL_DAYS = 30
KEEP_DAILY_DAYS = 730
KEEP_RAW_DAYS = 30
MIN_MANUAL_INTERVAL = 5.0       # seconds between two manual reads of the same disk
DAILY_RETRY_MINUTES = 30
DAILY_RETRIES = 6
SELFTEST_SHORT_MINUTES = 2      # used when the drive does not say
READ_FAILED_EVENT_HOURS = 24    # persist the same read failure at most this often
DEVICE_CACHE_SECONDS = 3600
TB = 10 ** 12
AUTO_RETRY_MINUTES = 15         # an automatic read put off by another drive's job / the helper lock
AUTO_RETRIES = 24               # ... is tried again this often (6 h)
NOT_LISTED_RETRY_SECONDS = 20  # a drive the dock check has not listed yet (just initialized)
TEMP_HYSTERESIS_C = 3           # a hot drive stays "hot" until it is this much below the limit

# Rated endurance (TBW, in TB = 10^12 bytes) by exact smartctl model name. SMART_RATED_TBW
# (if > 0) overrides this for every drive.
RATED_TBW_TB: dict[str, int] = {
    "Samsung SSD 870 EVO 250GB": 150, "Samsung SSD 870 EVO 500GB": 300, "Samsung SSD 870 EVO 1TB": 600,
    "Samsung SSD 870 EVO 2TB": 1200, "Samsung SSD 870 EVO 4TB": 2400,
    "Samsung SSD 860 EVO 250GB": 150, "Samsung SSD 860 EVO 500GB": 300, "Samsung SSD 860 EVO 1TB": 600,
    "Samsung SSD 860 EVO 2TB": 1200, "Samsung SSD 860 EVO 4TB": 2400,
    "Samsung SSD 870 QVO 1TB": 360, "Samsung SSD 870 QVO 2TB": 720, "Samsung SSD 870 QVO 4TB": 1440,
    "Samsung SSD 870 QVO 8TB": 2880,
    "CT250MX500SSD1": 100, "CT500MX500SSD1": 180, "CT1000MX500SSD1": 360, "CT2000MX500SSD1": 700,
}

# ATA attribute ids (Samsung first, then common fallbacks of other vendors).
A_REALLOC, A_POH, A_CYCLES = 5, 9, 12
A_WEAR = (177, 231, 233, 202, 169, 173)      # normalized VALUE counts down from 100 ...
# ... but only under one of these names: the same ids mean other things on other drives
# (233 is "Flash_Writes_GiB" on Phison/Kingston and "NAND_GB_Written_TLC" on SanDisk/WD,
# whose VALUE stays 100), so an attribute counts as the wear indicator by NAME.
WEAR_NAMES = frozenset(n.lower() for n in (
    "Wear_Leveling_Count", "SSD_Life_Left", "Percent_Lifetime_Remain", "Media_Wearout_Indicator",
    "Remaining_Lifetime_Perc", "Percent_Life_Remaining", "Ave_Block-Erase_Count", "Perc_Rated_Life_Remain",
    "Perc_Rated_Life_Used", "Lifetime_Remaining%", "Wear_Leveling", "SSD_Life_Remaining"))
INT64_MAX = 2 ** 63 - 1         # SQLite INTEGER; larger values are "not reported"
A_USED_RSVD = 179
A_PROG_FAIL = (181, 171)
A_ERASE_FAIL = (182, 172)
A_RUNTIME_BB = 183
A_UNCORRECTABLE = (187, 198)
A_TEMP = (190, 194)
A_CRC = 199
A_PENDING = 197
A_UNSAFE = (174, 192, 235)
A_WRITTEN = (241, 246)

_lock = threading.Lock()
_reading: set[str] = set()                     # device keys being read now
_reading_drives: dict[str, int] = {}           # device key → drive id, for registered drives being read
_last_manual: dict[str, float] = {}            # device key → monotonic time of the last manual read
_device_cache: dict[str, tuple[float, dict]] = {}   # device key → (monotonic, report) for unregistered disks
_pending: list[tuple[int, str]] = []           # (drive_id, trigger) when no scheduler runs (tests)
_last_fail_event: dict[int, tuple[str, float]] = {}


class HealthError(Exception):
    """A health request was refused. ``code`` is the HTTP status the API returns.
    ``retry``: a passing reason (another drive's job, the helper busy with another
    drive); automatic reads try again later instead of counting it as a failure."""

    def __init__(self, message: str, code: int = 409, retry: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retry = retry
        self.retry_after = retry_after


# ── Settings ─────────────────────────────────────────────────────────────

def _int(app, key: str, default: int) -> int:
    try:
        return int(app.config.get(key, default))
    except (TypeError, ValueError):
        return default


def enabled(app) -> bool:
    return bool(app.config.get("SMART_ENABLED", True))


def thresholds(app) -> dict:
    warn = max(1, min(99, _int(app, "SMART_WEAR_WARN_PCT", 80)))
    return {"temp_warn_c": _int(app, "SMART_TEMP_WARN_C", 60), "wear_warn_pct": warn,
            "wear_error_pct": max(warn, WEAR_ERROR_PCT)}


def rated_tbw_bytes(app, model: str | None) -> tuple[int | None, str]:
    """(rated endurance in bytes or None, where it came from)."""
    tbw = _int(app, "SMART_RATED_TBW", 0)
    if tbw > 0:
        return tbw * TB, "setting"
    tb = RATED_TBW_TB.get((model or "").strip())
    if tb:
        return tb * TB, "model"
    return None, ""


# ── Parsing smartctl JSON ────────────────────────────────────────────────

def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        v = int(v)
        # 128-bit NVMe counters or broken firmware: a value SQLite cannot store is
        # "not reported", never a crash.
        return v if -INT64_MAX <= v <= INT64_MAX else None
    return None


def _fit64(v):
    return v if v is None or -INT64_MAX <= v <= INT64_MAX else None


def _attrs(report: dict) -> dict[int, dict]:
    table = ((report.get("ata_smart_attributes") or {}).get("table")) or []
    out: dict[int, dict] = {}
    for a in table if isinstance(table, list) else []:
        if isinstance(a, dict) and _num(a.get("id")) is not None:
            out[int(a["id"])] = a
    return out


def _raw(a: dict | None):
    if not a:
        return None
    raw = a.get("raw") or {}
    v = _num(raw.get("value"))
    return v


def _raw_first_int(a: dict | None):
    """First integer of the raw string ('35 (Min/Max 16/54)' → 35): packed raw values."""
    if not a:
        return None
    m = re.match(r"^\s*(\d+)", str((a.get("raw") or {}).get("string") or ""))
    if m:
        return int(m.group(1))
    v = _raw(a)
    return v & 0xFF if v is not None else None


def _first_raw(attrs: dict, ids) -> tuple[int | None, int | None]:
    """(raw value, attribute id) of the first id present."""
    for i in ids:
        if i in attrs and _raw(attrs[i]) is not None:
            return _raw(attrs[i]), i
    return None, None


def _devstat(report: dict, page_no: int, name: str):
    pages = ((report.get("ata_device_statistics") or {}).get("pages")) or []
    for p in pages if isinstance(pages, list) else []:
        if not isinstance(p, dict) or p.get("number") != page_no:
            continue
        for row in p.get("table") or []:
            if isinstance(row, dict) and str(row.get("name", "")).lower() == name.lower():
                flags = row.get("flags") or {}
                if flags.get("valid") is False:
                    return None
                return _num(row.get("value"))
    return None


def _written_units(name: str, block: int) -> int | None:
    n = name.lower()
    if "32mib" in n:
        return 32 * 1024 ** 2
    if "gib" in n or n.endswith("_gb") or "_gb_" in n:
        return 1024 ** 3
    if "mib" in n:
        return 1024 ** 2
    if "lba" in n or "sector" in n:
        return block
    return None


def _selftest(report: dict) -> dict:
    st = ((report.get("ata_smart_data") or {}).get("self_test")) or {}
    status = st.get("status") or {}
    value = _num(status.get("value"))
    out = {"status": status.get("string"), "in_progress": bool(value is not None and value >> 4 == 0xF),
           "remaining_pct": _num(status.get("remaining_percent")),
           "short_minutes": _num((st.get("polling_minutes") or {}).get("short")),
           "extended_minutes": _num((st.get("polling_minutes") or {}).get("extended")),
           "last": None, "count": 0}
    log = report.get("ata_smart_self_test_log") or {}
    for part in ("extended", "standard"):
        tbl = (log.get(part) or {}).get("table")
        if isinstance(tbl, list) and tbl:
            first = tbl[0] if isinstance(tbl[0], dict) else {}
            s = first.get("status") or {}
            out["last"] = {"type": (first.get("type") or {}).get("string"),
                           "status": s.get("string"), "passed": s.get("passed"),
                           "hours": _num(first.get("lifetime_hours"))}
            out["count"] = len(tbl)
            break
    nv = (report.get("nvme_self_test_log") or {})
    if out["last"] is None and isinstance(nv.get("table"), list) and nv["table"]:
        first = nv["table"][0] or {}
        res = first.get("self_test_result") or {}
        out["last"] = {"type": (first.get("self_test_code") or {}).get("string"),
                       "status": res.get("string"), "passed": res.get("value") == 0,
                       "hours": _num(first.get("power_on_hours"))}
    return out


def parse(report: dict) -> dict:
    """smartctl -x -j output → flat summary. Missing values are None ("not reported")."""
    if not isinstance(report, dict):
        report = {}
    attrs = _attrs(report)
    nvme = report.get("nvme_smart_health_information_log")
    nvme = nvme if isinstance(nvme, dict) else None
    block = _num(report.get("logical_block_size")) or 512
    cap = _num((report.get("user_capacity") or {}).get("bytes")) or _num(report.get("nvme_total_capacity"))
    status = report.get("smart_status") or {}
    passed = status.get("passed") if isinstance(status.get("passed"), bool) else None
    smartctl = report.get("smartctl") or {}
    s: dict = {
        "model": report.get("model_name") or None,
        "serial": report.get("serial_number") or None,
        "firmware": report.get("firmware_version") or None,
        "capacity_bytes": cap,
        "protocol": ("nvme" if nvme is not None or (report.get("device") or {}).get("protocol") == "NVMe"
                     else "ata" if attrs else "unknown"),
        "smart_available": False,                     # set below: anything usable at all
        "passed": passed,
        "exit_status": _num(smartctl.get("exit_status")),
        "messages": [str(m.get("string"))[:300] for m in (smartctl.get("messages") or [])
                     if isinstance(m, dict) and m.get("string")][:5],
    }

    poh = _num((report.get("power_on_time") or {}).get("hours"))
    if poh is None:
        poh = _devstat(report, 1, "Power-on Hours")
    if poh is None:
        poh = _raw(attrs.get(A_POH))
    cycles = _num(report.get("power_cycle_count"))
    if cycles is None:
        cycles = _devstat(report, 1, "Lifetime Power-On Resets")
    if cycles is None:
        cycles = _raw(attrs.get(A_CYCLES))

    # Wear (percent of rated life used).
    wear, wear_src = _devstat(report, 7, "Percentage Used Endurance Indicator"), None
    if wear is not None:
        wear_src = "device statistics"
    else:
        for i in list(A_WEAR) + sorted(set(attrs) - set(A_WEAR)):
            a = attrs.get(i)
            if not a or str(a.get("name") or "").lower() not in WEAR_NAMES:
                continue
            v = _num(a.get("value"))
            if v is not None and 0 <= v <= 100:
                wear, wear_src = 100 - v, f"attribute {i} {a.get('name')}"
                break

    # Bytes written.
    written, written_src = None, None
    lsw = _devstat(report, 1, "Logical Sectors Written")
    if lsw is not None:
        written, written_src = lsw * block, "device statistics"
    else:
        for i in A_WRITTEN:
            a = attrs.get(i)
            unit = _written_units(str(a.get("name") or ""), block) if a else None
            if a and unit and _raw(a) is not None:
                written, written_src = _raw(a) * unit, f"attribute {i} {a.get('name')}"
                break

    # Temperature: current and highest seen.
    temp = _num((report.get("temperature") or {}).get("current"))
    if temp is None:
        temp = _devstat(report, 5, "Current Temperature")
    temp_max = _num((report.get("temperature") or {}).get("lifetime_max"))
    if temp_max is None:
        temp_max = _devstat(report, 5, "Highest Temperature")
    for i in A_TEMP:
        a = attrs.get(i)
        if not a:
            continue
        t = _raw_first_int(a)
        if temp is None and t is not None and 0 < t < 150:
            temp = t
        if temp_max is None:
            m = re.search(r"Min/Max\s+\d+/(\d+)", str((a.get("raw") or {}).get("string") or ""))
            if m:
                temp_max = int(m.group(1))
            elif i == 190 and _num(a.get("value")) is not None and t is not None \
                    and _num(a.get("value")) == 100 - t and _num(a.get("worst")) is not None:
                temp_max = 100 - _num(a.get("worst"))    # Samsung: VALUE = 100 - temperature
    if temp_max is not None and temp is not None and temp_max < temp:
        temp_max = temp

    unc, _ = _first_raw(attrs, A_UNCORRECTABLE)
    unsafe, unsafe_id = _first_raw(attrs, A_UNSAFE)
    prog, _ = _first_raw(attrs, A_PROG_FAIL)
    erase, _ = _first_raw(attrs, A_ERASE_FAIL)
    s.update({
        "power_on_hours": poh, "power_cycles": cycles,
        "wear_pct_used": wear, "wear_source": wear_src,
        "bytes_written": written, "written_source": written_src,
        "temp_c": temp, "temp_max_c": temp_max,
        "reallocated": _raw(attrs.get(A_REALLOC)),
        "pending": _raw(attrs.get(A_PENDING)),
        "uncorrectable": unc,
        "program_fail": prog, "erase_fail": erase,
        "runtime_bad_block": _raw(attrs.get(A_RUNTIME_BB)),
        "used_reserved": _raw(attrs.get(A_USED_RSVD)),
        "crc_errors": _raw(attrs.get(A_CRC)),
        "unsafe_shutdowns": unsafe,
        "unsafe_source": f"attribute {unsafe_id} {attrs[unsafe_id].get('name')}" if unsafe_id else None,
        "failing_now": [{"id": i, "name": a.get("name")} for i, a in sorted(attrs.items())
                        if str(a.get("when_failed") or "").upper() in ("FAILING_NOW", "NOW")],
        "failed_in_past": [{"id": i, "name": a.get("name")} for i, a in sorted(attrs.items())
                           if str(a.get("when_failed") or "").lower() in ("in_the_past", "past")],
        "error_log_count": None,
        "selftest": _selftest(report),
        "available_spare_low": False,
    })
    elog = report.get("ata_smart_error_log") or {}
    for part in ("extended", "summary"):
        if isinstance(elog.get(part), dict) and _num(elog[part].get("count")) is not None:
            s["error_log_count"] = _num(elog[part]["count"])
            break

    if nvme is not None:
        g = nvme.get
        s["power_on_hours"] = s["power_on_hours"] if s["power_on_hours"] is not None else _num(g("power_on_hours"))
        s["power_cycles"] = s["power_cycles"] if s["power_cycles"] is not None else _num(g("power_cycles"))
        if _num(g("percentage_used")) is not None:
            s["wear_pct_used"], s["wear_source"] = min(100, _num(g("percentage_used"))), "NVMe percentage used"
        if _num(g("data_units_written")) is not None:
            s["bytes_written"], s["written_source"] = _num(g("data_units_written")) * 512000, "NVMe data units written"
        if s["temp_c"] is None:
            s["temp_c"] = _num(g("temperature"))
        s["uncorrectable"] = _num(g("media_errors"))
        s["unsafe_shutdowns"] = _num(g("unsafe_shutdowns"))
        s["unsafe_source"] = "NVMe unsafe shutdowns"
        s["error_log_count"] = _num(g("num_err_log_entries"))
        spare, thr = _num(g("available_spare")), _num(g("available_spare_threshold"))
        s["available_spare_low"] = spare is not None and thr is not None and spare <= thr
        if _num(g("critical_warning")) and passed is None:
            s["passed"] = False
    for k in ("bytes_written", "capacity_bytes"):
        s[k] = _fit64(s[k])
    s["smart_available"] = s["passed"] is not None or any(
        s[k] is not None for k in ("power_on_hours", "power_cycles", "wear_pct_used", "bytes_written", "temp_c",
                                   "reallocated", "pending", "uncorrectable", "crc_errors", "unsafe_shutdowns"))
    return s


def trim_report(report: dict) -> dict:
    """The parts of smartctl's JSON worth keeping (a few KB instead of ~50 KB)."""
    if not isinstance(report, dict):
        return {}
    keep = {k: report[k] for k in ("model_name", "serial_number", "firmware_version", "user_capacity",
                                   "logical_block_size", "smart_status", "power_on_time", "power_cycle_count",
                                   "temperature", "nvme_smart_health_information_log", "device")
            if k in report}
    keep["smartctl"] = {k: (report.get("smartctl") or {}).get(k) for k in ("version", "exit_status", "messages")}
    attrs = []
    for a in ((report.get("ata_smart_attributes") or {}).get("table") or []):
        if isinstance(a, dict):
            attrs.append({"id": a.get("id"), "name": a.get("name"), "value": a.get("value"),
                          "worst": a.get("worst"), "thresh": a.get("thresh"),
                          "when_failed": a.get("when_failed") or "",
                          "raw": {"value": (a.get("raw") or {}).get("value"),
                                  "string": (a.get("raw") or {}).get("string")},
                          "prefailure": bool((a.get("flags") or {}).get("prefailure"))})
    if attrs:
        keep["ata_smart_attributes"] = {"table": attrs}
    pages = ((report.get("ata_device_statistics") or {}).get("pages")) or []
    if pages:
        keep["ata_device_statistics"] = {"pages": [
            {"number": p.get("number"), "name": p.get("name"),
             "table": [{"name": r.get("name"), "value": r.get("value"), "flags": {"valid": (r.get("flags") or {}).get("valid")}}
                       for r in (p.get("table") or []) if isinstance(r, dict)]}
            for p in pages if isinstance(p, dict)]}
    st = (report.get("ata_smart_data") or {}).get("self_test")
    if st:
        keep["ata_smart_data"] = {"self_test": st}
    log = report.get("ata_smart_self_test_log") or {}
    for part in ("extended", "standard"):
        if isinstance(log.get(part), dict):
            keep.setdefault("ata_smart_self_test_log", {})[part] = {
                "count": log[part].get("count"), "table": (log[part].get("table") or [])[:5]}
    if report.get("ata_smart_error_log"):
        keep["ata_smart_error_log"] = {k: {"count": (v or {}).get("count")}
                                       for k, v in report["ata_smart_error_log"].items() if isinstance(v, dict)}
    return keep


def pack(report: dict) -> bytes:
    return zlib.compress(json.dumps(trim_report(report), separators=(",", ":")).encode(), 9)


def unpack(blob) -> dict:
    if not blob:
        return {}
    try:
        return json.loads(zlib.decompress(blob).decode())
    except (zlib.error, ValueError, UnicodeDecodeError):
        return {}


# ── Analysis ─────────────────────────────────────────────────────────────

def _p(level: str, code: str, message: str, delta: bool = False) -> dict:
    return {"level": level, "code": code, "message": message, "delta": delta}


def _rise(cur, ref) -> int:
    if cur is None or ref is None:
        return 0
    return max(0, int(cur) - int(ref))


def analyze(s: dict, ref: dict | None = None, *, temp_warn_c: int = 60, wear_warn_pct: int = 80,
            wear_error_pct: int = WEAR_ERROR_PCT, early_removal: str | None = None,
            prev: dict | None = None, since: str = "since the last reading") -> list[dict]:
    """Problems of one parsed reading ``s``; ``ref`` is an earlier reading (same field names)
    to measure rises against, or None; ``since`` says which one ("since 2026-11-25").
    ``prev`` is the reading just before (pending sectors that stay, temperature
    hysteresis). Sorted worst first."""
    out: list[dict] = []
    if s.get("passed") is False:
        out.append(_p("error", "SMART_FAILED",
                      "the drive's own health check says FAILED: it expects to fail soon. Replace this drive"))
    if s.get("failing_now"):
        names = ", ".join(f"{a['id']} {a['name']}" for a in s["failing_now"])
        out.append(_p("error", "SMART_ATTR_FAILING", f"attribute(s) past the failure threshold now: {names}. "
                                                     "Replace this drive"))
    if s.get("failed_in_past"):
        names = ", ".join(f"{a['id']} {a['name']}" for a in s["failed_in_past"])
        out.append(_p("warning", "SMART_ATTR_FAILED_PAST", f"attribute(s) were past the failure threshold "
                                                           f"at some time: {names}"))
    last = (s.get("selftest") or {}).get("last") or {}
    if last.get("passed") is False:
        out.append(_p("error", "SMART_SELFTEST_FAILED",
                      f"the last self-test failed ({last.get('status') or 'failed'}"
                      + (f", at {last['hours']} power-on hours" if last.get("hours") is not None else "")
                      + "). Replace this drive"))
    if s.get("available_spare_low"):
        out.append(_p("error", "SMART_SPARE_LOW", "the spare area is used up. Replace this drive"))

    pending = s.get("pending")
    if pending:
        # One pending sector that comes and goes is a known firmware quirk of some drives
        # (Crucial MX500 toggles it during background work). More than one, or one that
        # is still there at the next reading, is real.
        if pending > 1 or (prev or {}).get("pending"):
            out.append(_p("error", "SMART_PENDING",
                          f"{pending} sector(s) are waiting to be reallocated (data there could not be read)"))
        else:
            out.append(_p("warning", "SMART_PENDING_ONE",
                          "1 sector is waiting to be reallocated. Some drives report this briefly during "
                          "background work; it becomes an error if it is still there at the next reading"))
    unc_rise = _rise(s.get("uncorrectable"), (ref or {}).get("uncorrectable"))
    if unc_rise:
        out.append(_p("error", "SMART_UNCORRECTABLE_RISING",
                      f"uncorrectable errors rose by {unc_rise} to {s['uncorrectable']} {since}: the drive could not "
                      "read back some data", True))
    elif s.get("uncorrectable"):
        out.append(_p("warning", "SMART_UNCORRECTABLE",
                      f"{s['uncorrectable']} uncorrectable error(s) recorded; watch whether the number grows"))

    rises = []
    for field, label in (("reallocated", "reallocated sectors"), ("used_reserved", "reserve blocks used"),
                         ("program_fail", "program failures"), ("erase_fail", "erase failures"),
                         ("runtime_bad_block", "bad blocks found")):
        r = _rise(s.get(field), (ref or {}).get(field))
        if r:
            rises.append(f"{label} +{r} (now {s[field]})")
    if rises:
        out.append(_p("warning", "SMART_MEDIA_RISING",
                      f"the flash is wearing out faster ({since}): " + ", ".join(rises)
                      + ". Plan to replace this drive if it keeps rising", True))
    elif s.get("reallocated"):
        out.append(_p("warning", "SMART_REALLOCATED",
                      f"{s['reallocated']} reallocated sector(s); watch whether the number grows"))

    crc = _rise(s.get("crc_errors"), (ref or {}).get("crc_errors"))
    if crc:
        out.append(_p("warning", "SMART_CRC_RISING",
                      f"{crc} new link (CRC) error(s) {since}, {s['crc_errors']} in total: this is the connection, "
                      "not the "
                      "SSD. Check the dock bay and the SSD's connector (dust, a loose fit); try another bay", True))
    unsafe = _rise(s.get("unsafe_shutdowns"), (ref or {}).get("unsafe_shutdowns"))
    if unsafe:
        if early_removal:
            out.append(_p("warning", "SMART_POWER_LOSS",
                          f"lost power unexpectedly {unsafe} time(s) {since} — pulled while "
                          f"powered? This matches the early removal ({early_removal}). Only remove a drive when "
                          "it shows SAFE TO REMOVE", True))
        else:
            out.append(_p("info", "SMART_POWER_LOSS",
                          f"lost power unexpectedly {unsafe} time(s) {since} — pulled while "
                          "powered? Harmless if the drive showed SAFE TO REMOVE (it was idle); if it was IN USE, "
                          "see the early-removal warning", True))

    temp = s.get("temp_c")
    prev_temp = (prev or {}).get("temp_c")
    if temp is not None and (temp > temp_warn_c or (
            prev_temp is not None and prev_temp > temp_warn_c and temp > temp_warn_c - TEMP_HYSTERESIS_C)):
        out.append(_p("warning", "SMART_HOT", f"temperature is {temp} °C (warning above {temp_warn_c} °C). "
                                              "Check the dock's airflow"))
    wear = s.get("wear_pct_used")
    if wear is not None and wear >= wear_error_pct:
        out.append(_p("error", "SMART_WORN_OUT", f"{wear} % of its rated life is used. Replace this drive"))
    elif wear is not None and wear >= wear_warn_pct:
        out.append(_p("warning", "SMART_WEAR", f"{wear} % of its rated life is used. Plan its replacement"))
    if s.get("error_log_count"):
        out.append(_p("info", "SMART_ERROR_LOG", f"{s['error_log_count']} error(s) in the drive's error log"))
    order = {"error": 0, "warning": 1, "info": 2}
    out.sort(key=lambda p: order.get(p["level"], 3))
    return out


def verdict(problems: list[dict], available: bool = True) -> str:
    if any(p["level"] == "error" for p in problems):
        return "fail"
    if any(p["level"] == "warning" for p in problems):
        return "warn"
    return "ok" if available else "unknown"


def summary_text(problems: list[dict], v: str) -> str:
    worst = [p for p in problems if p["level"] in ("error", "warning")]
    if not worst:
        return {"ok": "healthy", "unknown": "SMART not reported"}.get(v, v)
    text = worst[0]["message"]
    if len(worst) > 1:
        text += f" (+{len(worst) - 1} more)"
    return text[:500]


# ── Forecast ─────────────────────────────────────────────────────────────

def _fit(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Least-squares (slope, intercept) of y over x; None if x does not vary."""
    n = len(points)
    if n < 2:
        return None
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = sum((p[0] - mx) ** 2 for p in points)
    if sxx <= 0:
        return None
    slope = sum((p[0] - mx) * (p[1] - my) for p in points) / sxx
    return slope, my - slope * mx


def years_text(years: float | None) -> str:
    if years is None:
        return ""
    if years >= FORECAST_MAX_YEARS:
        return f"more than {FORECAST_MAX_YEARS} years"
    if years < 1:
        months = max(0, int(round(years * 12)))
        return "less than a month" if months == 0 else f"about {months} month{'s' if months != 1 else ''}"
    y = int(round(years))
    return f"about {y} year{'s' if y != 1 else ''}"


def _fmt_tb(b) -> str:
    if b is None:
        return "?"
    if b >= TB:
        return f"{b / TB:.1f} TB"
    return f"{b / 10 ** 9:.1f} GB"


def forecast(history: list[dict], rated_bytes: int | None, now: datetime | None = None) -> dict:
    """history: [{"taken_at": datetime, "wear_pct_used", "bytes_written"}] (any order)."""
    now = now or datetime.utcnow()
    rows = sorted((h for h in history if h.get("taken_at") is not None), key=lambda h: h["taken_at"])
    out = {"enough_history": False, "span_days": 0.0, "wear": None, "tbw": None, "years_left": None,
           "rated_tbw_bytes": rated_bytes, "text": ""}
    if not rows:
        out["text"] = "Not enough history yet: no reading so far."
        return out
    t0 = rows[0]["taken_at"]
    span = (rows[-1]["taken_at"] - t0).total_seconds() / 86400
    out["span_days"] = round(span, 1)
    if len(rows) < 2 or span < FORECAST_MIN_DAYS:
        out["text"] = (f"Not enough history yet: needs readings spanning at least {FORECAST_MIN_DAYS} days "
                       f"(first reading {t0:%Y-%m-%d}).")
        return out
    out["enough_history"] = True
    days_now = (now - t0).total_seconds() / 86400
    candidates: list[float] = []
    parts: list[str] = []

    wp = [((h["taken_at"] - t0).total_seconds() / 86400, float(h["wear_pct_used"]))
          for h in rows if h.get("wear_pct_used") is not None]
    wear_rough = None
    if len(wp) >= 2 and wp[-1][0] - wp[0][0] >= FORECAST_MIN_DAYS:
        fit = _fit(wp)
        w = {"per_year_pct": None, "date": None, "years_left": None, "current_pct": wp[-1][1]}
        steps = max(p[1] for p in wp) - min(p[1] for p in wp)
        # Wear is a whole percent: one step early on (0 → 1 % in the first week) would
        # extrapolate to a few years. Trust the wear line after 2 steps, or 1 step over
        # WEAR_TRUST_DAYS; until then the bytes-written estimate is used.
        if fit is not None and fit[0] > 0 and steps < 2 and wp[-1][0] - wp[0][0] < WEAR_TRUST_DAYS:
            w["rough"] = True
            wear_rough = fit
            parts.append(f"wear rose {steps:.0f} % so far, too little to extrapolate yet")
        elif fit is not None and fit[0] > 0:
            slope, icpt = fit
            at_now = max(wp[-1][1], slope * days_now + icpt)
            days_left = max(0.0, (100 - at_now) / slope)
            w.update(per_year_pct=round(slope * 365, 2), years_left=round(days_left / 365, 1),
                     date=(now + timedelta(days=min(days_left, 365 * 200))).date().isoformat())
            candidates.append(days_left / 365)
            parts.append(f"wear grows {slope * 365:.1f} % a year")
        else:
            parts.append("wear has not measurably changed yet")
        out["wear"] = w

    bp = [((h["taken_at"] - t0).total_seconds() / 86400, float(h["bytes_written"]))
          for h in rows if h.get("bytes_written") is not None]
    if len(bp) >= 2 and bp[-1][0] - bp[0][0] >= FORECAST_MIN_DAYS:
        fit = _fit(bp)
        t = {"per_day_bytes": None, "date": None, "years_left": None, "current_bytes": int(bp[-1][1]),
             "rated_bytes": rated_bytes}
        if fit is not None and fit[0] > 0:
            slope, icpt = fit
            t["per_day_bytes"] = int(slope)
            if rated_bytes:
                at_now = max(bp[-1][1], slope * days_now + icpt)
                days_left = max(0.0, (rated_bytes - at_now) / slope)
                t.update(years_left=round(days_left / 365, 1),
                         date=(now + timedelta(days=min(days_left, 365 * 200))).date().isoformat())
                candidates.append(days_left / 365)
                parts.append(f"writes {_fmt_tb(slope)}/day of {_fmt_tb(rated_bytes)} rated")
            else:
                parts.append(f"writes {_fmt_tb(slope)}/day (rated endurance unknown: set SMART_RATED_TBW)")
        out["tbw"] = t

    if not candidates and wear_rough is not None:
        # Nothing better (rated endurance unknown): the rough wear line, said as such.
        slope, icpt = wear_rough
        at_now = max(wp[-1][1], slope * days_now + icpt)
        days_left = max(0.0, (100 - at_now) / slope)
        out["years_left"] = round(days_left / 365, 1)
        out["text"] = (f"Roughly {years_text(days_left / 365)} left (a first estimate from a 1 % step in wear; "
                       f"it gets better with more history; {'; '.join(parts)}).")
        return out
    if candidates:
        out["years_left"] = round(min(candidates), 1)
        out["text"] = f"{years_text(min(candidates)).capitalize()} left at the current rate ({'; '.join(parts)})."
    elif parts:
        out["text"] = f"No end in sight at the current rate ({'; '.join(parts)})."
    else:
        out["text"] = "The drive reports neither wear nor bytes written, so no forecast is possible."
    return out


# ── Storage ──────────────────────────────────────────────────────────────

_FAMILY = {"SMART_REALLOCATED": "SMART_MEDIA_RISING", "SMART_UNCORRECTABLE": "SMART_UNCORRECTABLE_RISING"}

_SNAP_FIELDS = ("passed", "power_on_hours", "power_cycles", "wear_pct_used", "temp_c", "temp_max_c",
                "reallocated", "pending", "uncorrectable", "crc_errors", "unsafe_shutdowns",
                "program_fail", "erase_fail", "runtime_bad_block", "used_reserved")


def _snap_values(snap) -> dict:
    d = {f: getattr(snap, f) for f in _SNAP_FIELDS}
    d["bytes_written"] = snap.tbw_bytes
    return d


def _readings(drive):
    """Query of the readings of ``drive``'s CURRENT SSD. A Drive can be pointed at another
    SSD (a clone accepted on the dashboard, which changes its serial); the old SSD's
    readings stay in the history table but never count for the new one."""
    from sqlalchemy import or_
    from app.models import DriveHealth
    q = DriveHealth.query.filter(DriveHealth.drive_id == drive.id)
    ser = _norm_serial(drive.serial)
    if ser:
        q = q.filter(or_(DriveHealth.serial.is_(None), DriveHealth.serial == ser))
    return q


def _baseline(drive, before: datetime, exclude_id: int | None = None):
    """The latest reading at least RECENT_DAYS older than ``before``; else the oldest one."""
    from app.models import DriveHealth
    q = _readings(drive)
    if exclude_id is not None:
        q = q.filter(DriveHealth.id != exclude_id)
    old = (q.filter(DriveHealth.taken_at <= before - timedelta(days=RECENT_DAYS))
           .order_by(DriveHealth.taken_at.desc()).first())
    return old or q.order_by(DriveHealth.taken_at.asc()).first()


def _early_removal(drive) -> str | None:
    if drive.unsafe_removal_at:
        return f"{drive.unsafe_removal_detail or 'removed while in use'}, {drive.unsafe_removal_at:%Y-%m-%d %H:%M} UTC"
    return None


def record(app, drive, report: dict, trigger: str, now: datetime | None = None):
    """Store one reading of ``drive`` (smartctl JSON), update the drive's summary columns,
    and report what changed. Returns the DriveHealth row."""
    from app import db
    from app.models import DriveHealth
    from app.services.events import event

    now = now or datetime.utcnow()
    trigger = trigger if trigger in TRIGGERS else "manual"
    s = parse(report)
    prev = _readings(drive).order_by(DriveHealth.taken_at.desc(), DriveHealth.id.desc()).first()
    base = _baseline(drive, now)
    th = thresholds(app)
    early = _early_removal(drive)
    prev_v = _snap_values(prev) if prev is not None else None
    problems = analyze(s, _snap_values(base) if base is not None else None, early_removal=early, prev=prev_v,
                       since=f"since {base.taken_at:%Y-%m-%d}" if base is not None else "since the last reading",
                       **th)
    v = verdict(problems, s["smart_available"])
    snap = DriveHealth(
        drive_id=drive.id, serial=_norm_serial(drive.serial or s.get("serial")) or None,
        taken_at=now, trigger=trigger, verdict=v, passed=s["passed"],
        power_on_hours=s["power_on_hours"], power_cycles=s["power_cycles"], wear_pct_used=s["wear_pct_used"],
        tbw_bytes=s["bytes_written"], temp_c=s["temp_c"], temp_max_c=s["temp_max_c"],
        reallocated=s["reallocated"], pending=s["pending"], uncorrectable=s["uncorrectable"],
        crc_errors=s["crc_errors"], unsafe_shutdowns=s["unsafe_shutdowns"], program_fail=s["program_fail"],
        erase_fail=s["erase_fail"], runtime_bad_block=s["runtime_bad_block"], used_reserved=s["used_reserved"],
        problems=json.dumps(problems), raw=pack(report))
    db.session.add(snap)
    drive.smart_checked_at = now
    drive.smart_verdict = v
    drive.smart_passed = s["passed"]
    drive.smart_wear_pct = s["wear_pct_used"]
    drive.smart_temp_c = s["temp_c"]
    drive.smart_summary = summary_text(problems, v)
    drive.smart_error = None
    st = s.get("selftest") or {}
    if s.get("model") and not drive.model:
        drive.model = s["model"][:128]
    db.session.commit()

    # Events: each change once (compared with the previous reading).
    vs_prev = analyze(s, prev_v, early_removal=early, prev=prev_v, **th)
    prev_codes = set()
    if prev is not None:
        try:
            prev_codes = {p.get("code") for p in json.loads(prev.problems or "[]")}
        except (ValueError, TypeError):
            prev_codes = set()
    for p in vs_prev:
        # A plain count that was reported as a rise before is not new.
        new = p["delta"] or (p["code"] not in prev_codes and _FAMILY.get(p["code"]) not in prev_codes)
        if not new or p["level"] == "info" and p["code"] != "SMART_POWER_LOSS":
            continue
        # info (a power loss of an idle drive, which a grab-and-go pull can cause) stays INFO
        level = {"error": "ERROR", "warning": "WARNING"}.get(p["level"], "INFO")
        event(level, p["code"], f"{drive.name}: {p['message']}", drive=drive.name)
    if prev is not None and prev.verdict in ("warn", "fail") and v == "ok":
        event("INFO", "SMART_OK", f"{drive.name}: SMART looks healthy again", drive=drive.name)
    event("INFO", "SMART_READ", f"{drive.name}: SMART {v} ({trigger})"
          + (f", wear {s['wear_pct_used']} %" if s["wear_pct_used"] is not None else "")
          + (f", {s['power_on_hours']} h" if s["power_on_hours"] is not None else "")
          + (f", {s['temp_c']} °C" if s["temp_c"] is not None else "")
          + (", self-test running" if st.get("in_progress") else ""),
          persist=False, drive=drive.name)
    return snap


def forget_summary(drive) -> None:
    """The drive now stands for another SSD (accept_device changed its serial): clear the
    summary of the old one. Its readings stay, but _readings() no longer counts them."""
    for col in ("smart_checked_at", "smart_verdict", "smart_passed", "smart_wear_pct", "smart_temp_c",
                "smart_summary", "smart_error", "smart_error_at", "smart_selftest_at"):
        setattr(drive, col, None)


def _note_failure(drive, msg: str) -> None:
    from app import db
    from app.services.events import event
    drive.smart_error = msg[:500]
    drive.smart_error_at = datetime.utcnow()
    db.session.commit()
    last = _last_fail_event.get(drive.id)
    now = time.monotonic()
    persist = last is None or last[0] != msg or now - last[1] > READ_FAILED_EVENT_HOURS * 3600
    if persist:
        _last_fail_event[drive.id] = (msg, now)
    event("WARNING", "SMART_READ_FAILED", f"{drive.name}: could not read SMART: {msg}", persist=persist,
          drive=drive.name)


# ── Reading ──────────────────────────────────────────────────────────────

def _norm_serial(s) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(s or "")).upper()


def _device_of(drive) -> dict | None:
    from app.services import drive_manager
    return next((d for d in drive_manager.current_devices()
                 if d.get("drive_id") == drive.id and d.get("kind") == "drive"), None)


def busy_reason(drive) -> str | None:
    """Why ``drive`` must not be read now (a job is running on it, or it is mounted)."""
    from app.models import Job
    from app.services import drive_manager
    running = Job.query.filter(Job.drive_id == drive.id, Job.status == "running").first()
    if running is not None:
        what = "copying" if running.kind == "sync" else f"busy with a {running.kind} job"
        return (f"{drive.name} is {what} right now. SMART is not read during a job (the dock's USB bridge "
                "could stumble); it is read automatically when the job has finished")
    if drive_manager.is_mounted(drive):
        return f"{drive.name} is mounted right now; try again when it shows SAFE TO REMOVE"
    return None


def dock_busy_reason(drive) -> str | None:
    """Automatic reads also wait while a job works on ANOTHER drive in the dock: the bays
    may share one USB bridge or hub, and the reading can wait (it is retried)."""
    from app.models import Job
    other = (Job.query.filter(Job.status == "running", Job.drive_id.isnot(None), Job.drive_id != drive.id)
             .first())
    if other is not None:
        return f"a {other.kind} job is running on another drive in the dock; the reading is retried later"
    return None


def _claim(key: str, manual: bool, drive_id: int | None = None) -> None:
    with _lock:
        if key in _reading:
            raise HealthError("SMART of this drive is being read right now; try again in a few seconds", 429)
        if manual:
            last = _last_manual.get(key)
            if last is not None and time.monotonic() - last < MIN_MANUAL_INTERVAL:
                raise HealthError("SMART was read a moment ago; try again in a few seconds", 429)
            _last_manual[key] = time.monotonic()
        _reading.add(key)
        if drive_id is not None:
            _reading_drives[key] = drive_id


def _release(key: str) -> None:
    with _lock:
        _reading.discard(key)
        _reading_drives.pop(key, None)


def is_reading(key: str | None) -> bool:
    return bool(key) and key in _reading


def drive_being_read(drive_id: int | None) -> bool:
    """True while SMART of this registered drive is being read (drive_manager waits for it
    before it mounts the drive)."""
    return drive_id is not None and drive_id in list(_reading_drives.values())


def read_drive(app, drive_id: int, trigger: str = "manual"):
    """Read and store the SMART report of a registered drive in the dock. Returns the
    DriveHealth row; raises HealthError (refused) or DriveError (the read failed)."""
    from app import db
    from app.models import Drive
    from app.services.drives import DriveError, get_backend
    from app.services.drives.base import DriveBusyError

    drive = db.session.get(Drive, drive_id)
    if drive is None:
        raise HealthError(f"drive #{drive_id} not found", 404)
    if not drive.present:
        raise HealthError(f"{drive.name} is not in the dock")
    dev = _device_of(drive)
    if dev is None:
        # E.g. just initialized: the next dock poll lists it as a drive within seconds.
        raise HealthError(f"{drive.name} is not in the last dock check (or its identity is in question); "
                          "try again in a few seconds", retry=True, retry_after=NOT_LISTED_RETRY_SECONDS)
    why = busy_reason(drive)
    if why:
        raise HealthError(why)
    if trigger != "manual":
        why = dock_busy_reason(drive)
        if why:
            raise HealthError(why, retry=True)
    key = dev["key"]
    _claim(key, trigger == "manual", drive.id)
    try:
        # Claimed first, checked again: a job that reserved the mount in between wins
        # (its mount in turn waits while this drive is being read; see drive_manager).
        why = busy_reason(drive)
        if why:
            raise HealthError(why)
        info = get_backend(app).find(key)
        if info is None:
            raise HealthError(f"{drive.name} just left the dock")
        try:
            report = get_backend(app).smart_report(info)
        except DriveBusyError as exc:
            raise HealthError(f"{exc}", 429, retry=True) from exc
        except DriveError as exc:
            _note_failure(drive, str(exc))
            raise
        serial = report.get("serial_number") if isinstance(report, dict) else None
        if drive.serial and serial and _norm_serial(serial) != _norm_serial(drive.serial):
            msg = f"the disk answered with serial {serial}, not {drive.serial}; reading discarded"
            _note_failure(drive, msg)
            raise DriveError(msg)
        return record(app, drive, report, trigger)
    finally:
        _release(key)


def read_device(app, device_key: str) -> dict:
    """Manual read of any dock disk (blank and foreign ones too). A registered drive is
    stored like read_drive(); anything else is only returned (and cached for the dock
    cards). Returns {"device_key", "drive_id", "summary", "problems", "verdict"}."""
    from app import db
    from app.models import Drive
    from app.services import drive_manager
    from app.services.drives import DriveError, get_backend
    from app.services.drives.base import DriveBusyError

    dev = next((d for d in drive_manager.current_devices() if d.get("key") == device_key), None)
    if dev is None:
        raise HealthError("that device is not in the dock (refresh the page)")
    if dev.get("kind") == "outside_dock":
        raise HealthError(f"{dev.get('dev_path')} is not on the pinned dock; it is not touched")
    if dev.get("kind") == "drive" and dev.get("drive_id"):
        snap = read_drive(app, dev["drive_id"], "manual")
        return {"device_key": device_key, "drive_id": dev["drive_id"], **snapshot_dict(snap, detail=True)}
    if dev.get("busy") or dev.get("mounted"):
        raise HealthError(f"{dev.get('dev_path')} is in use right now; try again later")
    if dev.get("drive_id"):
        drive = db.session.get(Drive, dev["drive_id"])
        if drive is not None and busy_reason(drive):
            raise HealthError(busy_reason(drive))
    _claim(device_key, True)
    try:
        info = get_backend(app).find(device_key)
        if info is None:
            raise HealthError("that device just left the dock")
        report = get_backend(app).smart_report(info)
    except DriveBusyError as exc:
        raise HealthError(f"{exc}", 429, retry=True) from exc
    finally:
        _release(device_key)
    s = parse(report)
    problems = analyze(s, None, **thresholds(app))
    v = verdict(problems, s["smart_available"])
    _device_cache[device_key] = (time.monotonic(), {"verdict": v, "wear_pct_used": s["wear_pct_used"],
                                                    "summary": summary_text(problems, v),
                                                    "checked_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z"})
    return {"device_key": device_key, "drive_id": None, "verdict": v, "summary": summary_text(problems, v),
            "problems": problems, "values": s}


def start_selftest(app, drive_id: int) -> str:
    """Start the drive's own short self-test (non-destructive, runs inside the SSD)."""
    from app import db
    from app.models import Drive
    from app.services.drives import DriveError, get_backend
    from app.services.drives.base import DriveBusyError
    from app.services.events import event

    drive = db.session.get(Drive, drive_id)
    if drive is None:
        raise HealthError(f"drive #{drive_id} not found", 404)
    if not drive.present:
        raise HealthError(f"{drive.name} is not in the dock")
    dev = _device_of(drive)
    if dev is None:
        raise HealthError(f"{drive.name} is not in the last dock check; try again in a few seconds")
    from app.models import Job
    if Job.query.filter(Job.drive_id == drive.id, Job.status.in_(("queued", "running"))).first() is not None:
        raise HealthError(f"{drive.name} has a job queued or running; start the self-test when it has finished")
    why = busy_reason(drive)
    if why:
        raise HealthError(why)
    key = dev["key"]
    _claim(key, False)
    try:
        info = get_backend(app).find(key)
        if info is None:
            raise HealthError(f"{drive.name} just left the dock")
        try:
            get_backend(app).smart_selftest(info, "short")
        except DriveBusyError as exc:
            raise HealthError(f"{exc}", 429, retry=True) from exc
        except DriveError as exc:
            raise HealthError(f"could not start the self-test: {exc}") from exc
    finally:
        _release(key)
    drive.smart_selftest_at = datetime.utcnow()
    db.session.commit()
    minutes = SELFTEST_SHORT_MINUTES
    event("INFO", "SMART_SELFTEST", f"{drive.name}: short self-test started (about {minutes} min; read-only, "
          "inside the SSD)", drive=drive.name)
    _schedule(app, drive.id, "manual", delay_seconds=(minutes + 1) * 60)
    return (f"Short self-test of {drive.name} started. It runs inside the SSD for about {minutes} minutes and "
            "does not change any data; the result is read automatically in about "
            f"{minutes + 1} minutes. Removing the drive meanwhile only cancels the test.")


# ── Automatic reads ──────────────────────────────────────────────────────

def _schedule(app, drive_id: int, trigger: str, delay_seconds: float = 0, attempt: int = 0) -> bool:
    try:
        from app.services import scheduler
        run_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        scheduler.schedule_once(app, run_at, auto_read, [app, drive_id, trigger, attempt])
        return True
    except Exception:
        with _lock:
            if (drive_id, trigger) not in _pending and len(_pending) < 100:
                _pending.append((drive_id, trigger))
        return False


def request(app, drive_id: int, trigger: str) -> bool:
    """Ask for an automatic reading of a registered drive (never blocks). Returns False
    when SMART monitoring is off."""
    if app is None or not enabled(app) or trigger not in TRIGGERS:
        return False
    _schedule(app, drive_id, trigger)
    return True


def auto_read(app, drive_id: int, trigger: str, attempt: int = 0) -> None:
    """Body of an automatic reading (scheduler thread, inside an app context). Never raises."""
    from app import db
    from app.models import Drive
    from app.services import drive_manager
    from app.services.drives import DriveError
    try:
        db.session.expire_all()
        drive = db.session.get(Drive, drive_id)
        if drive is None or not drive.present or drive_manager.is_ambiguous(drive):
            return
        try:
            read_drive(app, drive_id, trigger)
        except HealthError as exc:
            if exc.retry and attempt < AUTO_RETRIES:
                # Another drive is busy, the helper is busy with another drive, or the dock
                # check has not listed the drive yet: not a failure of this drive; try
                # again later (no event, no error shown).
                _schedule(app, drive_id, trigger, exc.retry_after or AUTO_RETRY_MINUTES * 60, attempt + 1)
            elif attempt < DAILY_RETRIES and exc.code == 409 and not exc.retry:
                # This drive itself is busy (an insert sync, the initialize job finishing,
                # a scrub queued after the sync).
                _schedule(app, drive_id, trigger, DAILY_RETRY_MINUTES * 60, attempt + 1)
            logger.info("SMART %s read of %s skipped: %s", trigger, drive.name, exc)
        except DriveError as exc:
            logger.warning("SMART %s read of %s failed: %s", trigger, drive.name, exc)
    except Exception:
        db.session.rollback()
        logger.exception("SMART read of drive %s failed", drive_id)


def run_pending(app) -> int:
    """Run the readings queued while no scheduler runs (tests, scripts). Returns how many."""
    with _lock:
        todo = list(_pending)
        _pending.clear()
    for drive_id, trigger in todo:
        auto_read(app, drive_id, trigger)
    return len(todo)


def daily(app) -> int:
    """Scheduler: queue a reading of every registered drive in the dock."""
    from app.models import Drive
    if not enabled(app):
        return 0
    n = 0
    for d in Drive.query.filter(Drive.present.is_(True)).order_by(Drive.name).all():
        if request(app, d.id, "daily"):
            n += 1
    return n


# ── Retention ────────────────────────────────────────────────────────────

def trim_snapshots(now: datetime | None = None) -> int:
    """Thin old readings out (see the module docstring). Returns rows deleted."""
    from app import db
    from app.models import DriveHealth

    now = now or datetime.utcnow()
    rows = (db.session.query(DriveHealth.id, DriveHealth.drive_id, DriveHealth.taken_at)
            .filter(DriveHealth.taken_at < now - timedelta(days=KEEP_ALL_DAYS))
            .order_by(DriveHealth.drive_id, DriveHealth.taken_at.desc(), DriveHealth.id.desc()).all())
    keep_bucket: set = set()
    doomed: list[int] = []
    for rid, did, ts in rows:
        bucket = (did, ts.date()) if ts >= now - timedelta(days=KEEP_DAILY_DAYS) else (did, ts.year, ts.month)
        if bucket in keep_bucket:
            doomed.append(rid)
        else:
            keep_bucket.add(bucket)
    for i in range(0, len(doomed), 500):
        DriveHealth.query.filter(DriveHealth.id.in_(doomed[i:i + 500])).delete(synchronize_session=False)
    newest = []
    for (did,) in db.session.query(DriveHealth.drive_id).distinct().all():
        row = (db.session.query(DriveHealth.id).filter(DriveHealth.drive_id == did)
               .order_by(DriveHealth.taken_at.desc(), DriveHealth.id.desc()).first())
        if row is not None:
            newest.append(row[0])
    (DriveHealth.query.filter(DriveHealth.taken_at < now - timedelta(days=KEEP_RAW_DAYS),
                              DriveHealth.raw.isnot(None), DriveHealth.id.notin_(newest or [0]))
     .update({DriveHealth.raw: None}, synchronize_session=False))
    db.session.commit()
    return len(doomed)


# ── Views ────────────────────────────────────────────────────────────────

def _iso(dt) -> str | None:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


def snapshot_dict(snap, detail: bool = False) -> dict:
    try:
        problems = json.loads(snap.problems or "[]")
    except (ValueError, TypeError):
        problems = []
    d = {"id": snap.id, "taken_at": _iso(snap.taken_at), "trigger": snap.trigger, "verdict": snap.verdict,
         "passed": snap.passed, "power_on_hours": snap.power_on_hours, "power_cycles": snap.power_cycles,
         "wear_pct_used": snap.wear_pct_used, "bytes_written": snap.tbw_bytes, "temp_c": snap.temp_c,
         "temp_max_c": snap.temp_max_c, "reallocated": snap.reallocated, "pending": snap.pending,
         "uncorrectable": snap.uncorrectable, "crc_errors": snap.crc_errors,
         "unsafe_shutdowns": snap.unsafe_shutdowns, "program_fail": snap.program_fail,
         "erase_fail": snap.erase_fail, "runtime_bad_block": snap.runtime_bad_block,
         "used_reserved": snap.used_reserved, "problems": problems,
         "summary": summary_text(problems, snap.verdict or "unknown")}
    if detail:
        report = unpack(snap.raw)
        s = parse(report) if report else {}
        d["model"] = s.get("model")
        d["firmware"] = s.get("firmware")
        d["selftest"] = s.get("selftest")
        d["error_log_count"] = s.get("error_log_count")
        d["wear_source"] = s.get("wear_source")
        d["written_source"] = s.get("written_source")
        d["attributes"] = [{"id": a.get("id"), "name": a.get("name"), "value": a.get("value"),
                            "worst": a.get("worst"), "thresh": a.get("thresh"),
                            "raw": (a.get("raw") or {}).get("string"), "when_failed": a.get("when_failed") or ""}
                           for a in ((report.get("ata_smart_attributes") or {}).get("table") or [])]
    return d


def drive_summary(drive) -> dict:
    """Small per-drive summary (dashboard badge, /api/devices). The same as the drive's
    own ``smart_dict()`` (no verdict while SMART_ENABLED is off)."""
    return drive.smart_dict()


def device_summary(dev: dict) -> dict | None:
    """SMART summary of a dock device: its drive's, or the last manual read of an
    unregistered disk (kept DEVICE_CACHE_SECONDS)."""
    cached = _device_cache.get(dev.get("key"))
    if cached is not None and time.monotonic() - cached[0] < DEVICE_CACHE_SECONDS:
        return dict(cached[1])
    return None


def _downsample(rows: list, limit: int) -> list:
    if len(rows) <= limit:
        return rows
    step = len(rows) / limit
    out = [rows[int(i * step)] for i in range(limit)]
    if out[-1] is not rows[-1]:
        out[-1] = rows[-1]
    return out


def history(app, drive, days: int = KEEP_DAILY_DAYS, limit: int = 400) -> dict:
    """Latest reading (with attributes), history points and forecast for the API/UI."""
    from app.models import DriveHealth
    rows = (_readings(drive).filter(DriveHealth.taken_at >= datetime.utcnow() - timedelta(days=days))
            .order_by(DriveHealth.taken_at.asc(), DriveHealth.id.asc()).all())
    latest = _readings(drive).order_by(DriveHealth.taken_at.desc(), DriveHealth.id.desc()).first()
    rated, rated_src = rated_tbw_bytes(app, (parse(unpack(latest.raw)).get("model") if latest and latest.raw else None)
                                       or drive.model)
    fc = forecast([{"taken_at": r.taken_at, "wear_pct_used": r.wear_pct_used, "bytes_written": r.tbw_bytes}
                   for r in rows], rated)
    fc["rated_source"] = rated_src
    pts = [{"t": _iso(r.taken_at), "wear": r.wear_pct_used, "written": r.tbw_bytes, "temp": r.temp_c,
            "hours": r.power_on_hours, "verdict": r.verdict} for r in _downsample(rows, limit)]
    dev = _device_of(drive) if drive.present else None
    return {"drive_id": drive.id, "drive_name": drive.name, "enabled": enabled(app),
            "summary": drive_summary(drive), "latest": snapshot_dict(latest, detail=True) if latest else None,
            "history": pts, "count": len(rows), "forecast": fc, "thresholds": thresholds(app),
            "reading": is_reading(dev.get("key") if dev else None), "present": bool(drive.present)}


def reset_state() -> None:
    """Tests: forget module state."""
    with _lock:
        _reading.clear()
        _reading_drives.clear()
        _last_manual.clear()
        _device_cache.clear()
        _pending.clear()
        _last_fail_event.clear()
