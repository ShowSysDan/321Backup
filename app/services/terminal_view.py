"""
Status readout over SSH: the snapshot builder and the pure screen renderer.

``build_snapshot(app)`` collects everything the readout shows into one plain dict,
using the same service functions as the dashboard and /api/status (so HEALTH, alerts,
"Which drive do I take?" and the bay states always agree with the web page). It is
called from the readout's own thread (app/services/terminal.py) inside an app context,
once per refresh, and every connected viewer renders from that one snapshot.

``render(snapshot, cols, rows, unicode=True, wrap=False)`` turns a snapshot into
exactly ``rows`` lines that are each exactly ``cols`` visible characters wide. It is
pure (no I/O, no clock) so it is unit-tested without SSH. Rules it keeps:

* Colors are the 16 standard SGR colors only (30-37/40-47 and their bright 90-97/
  100-107 forms, plus bold and blink). Never 256-color or truecolor: PuTTY, Windows
  Terminal and macOS Terminal all show these the same way.
* Every string that comes from data (drive names, models, event messages, alerts...)
  goes through ``clean()``: control characters (ESC included), format characters such
  as bidi overrides, combining marks and double-width characters are removed or
  replaced, so content can never inject escape sequences or break the column grid.
* ``unicode=False`` draws with plain ASCII (+-| # .) for "dumb"/vt100 terminals and
  clients without a UTF-8 locale.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import unicodedata
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)

MIN_COLS, MIN_ROWS = 40, 10              # below this: "make the window bigger"
COMPACT_COLS, COMPACT_ROWS = 110, 30     # the big-log layout (log "big") needs at least this
BAYS_COLS, BAYS_ROWS = 72, 16            # bay boxes need at least this; smaller: one-line list
TWO_COL_MIN_W, TWO_COL_MAX_H = 40, 16    # a bay box this wide and this short: badge left, details right
LOG_MODES = ("small", "off", "big")      # the l key cycles through these
SMALL_LOG_LINES = 3
MAX_COLS, MAX_ROWS = 300, 120            # larger windows are drawn at this size
BAYS = 4
MAX_EVENTS = 150                         # log panel history kept in a snapshot
MAX_EXTRA = 8                            # devices beyond the 4 bays

ALLOWED_SGR = frozenset({0, 1, 5, 7, 22, 25, 27, 39, 49}
                        | set(range(30, 38)) | set(range(40, 48))
                        | set(range(90, 98)) | set(range(100, 108)))

# ── Colors (16-color SGR) ──────────────────────────────────────────────────
C_BAR = "97;44"           # header bar: bright white on blue
C_BAR_BOLD = "1;97;44"
C_OK = "30;42"            # black on green
C_WARN = "30;43"          # black on yellow
C_DOWN = "1;97;41"        # bright white on red
C_KEY = "30;46"           # key labels: black on cyan (htop style)
C_TAKE = "1;30;42"         # the drive to take: black on green (badge and TAKE tag)
C_SAFE = "1;97;44"         # safe to remove, but not the one to take: white on blue
C_GREY = "90"
C_RED = "1;31"
C_YELLOW = "33"
C_GREEN = "32"
C_CYAN = "36"
C_NAME = "1;93"
C_TITLE = "1;97"
C_BLINK = "5;1;93"
C_LEVEL = {"ERROR": "1;31", "WARNING": "33", "INFO": "36"}

UNI = dict(h="─", v="│", tl="┌", tr="┐", bl="└", br="┘", full="█", empty="░", free="░", rsv="▒", dot="·",
           deg="°C", ell="…", dash="—", mark="◉", arrow="»")
ASC = dict(h="-", v="|", tl="+", tr="+", bl="+", br="+", full="#", empty=".", free=".", rsv="=", dot="-",
           deg=" C", ell="~", dash="-", mark="*", arrow=">")

_ASCII_MAP = {"—": "-", "–": "-", "·": "-", "…": "...", "°": "", "‘": "'", "’": "'",
              "“": '"', "”": '"', "→": "->", "←": "<-", "×": "x", "≥": ">=", "≤": "<=",
              "µ": "u", " ": " ", "•": "*", "✓": "v", "✗": "x"}
_DROP_CATS = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me"})
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean(value, ascii_only: bool = False) -> str:
    """Display-safe single-line text: every character is printable and one cell wide.

    Control characters (C0, C1, DEL — ESC included), format characters (bidi
    overrides, zero-width joiners), surrogates, private-use and unassigned code points
    and combining marks are dropped; line/paragraph separators, tabs and newlines become
    spaces; double-width characters become '?'. With ``ascii_only`` common punctuation
    is transliterated and anything else outside ASCII becomes '?'."""
    if value is None:
        return ""
    s = str(value)
    if s.isascii() and s.isprintable():
        return s
    out = []
    for ch in s:
        if ch in "\t\n\r\x0b\x0c  \x85":
            out.append(" ")
            continue
        o = ord(ch)
        if o < 0x20 or 0x7f <= o < 0xa0:
            continue
        if o < 0x7f:
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in _DROP_CATS:
            continue
        if cat in ("Zl", "Zp"):
            out.append(" ")
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            out.append("?")
            continue
        if ascii_only:
            out.append(_ASCII_MAP.get(ch, "?"))
            continue
        out.append(ch)
    return "".join(out)


def visible(line: str) -> str:
    """A rendered line without its SGR sequences (what the viewer sees)."""
    return _SGR_RE.sub("", line)


def sgr_codes(line: str) -> set[int]:
    """Every SGR parameter used in a rendered line (tests check ALLOWED_SGR)."""
    codes: set[int] = set()
    for m in _SGR_RE.finditer(line):
        body = m.group(0)[2:-1]
        for p in body.split(";"):
            codes.add(int(p) if p else 0)
    return codes


# ── Formatting helpers (used by the snapshot builder) ──────────────────────

def fmt_bytes(n) -> str:
    if n is None:
        return "?"
    v = float(n)
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    i = 0
    while abs(v) >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.0f} B" if i == 0 else f"{v:.1f} {units[i]}"


def fmt_short(n) -> str:
    """Bytes in at most ~5 characters for tight boxes: 153G, 1.2T, 870M."""
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "K", "M", "G", "T", "P"):
        if abs(n) < 1024 or unit == "P":
            if unit == "B":
                return f"{int(n)}B"
            return f"{n:.1f}{unit}" if abs(n) < 10 else f"{n:.0f}{unit}"
        n /= 1024
    return "?"


def _local(dt_utc_naive: datetime | None) -> datetime | None:
    if dt_utc_naive is None:
        return None
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone()


def _next_run_text(iso: str | None, now: datetime) -> str | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso).astimezone()
    except (TypeError, ValueError):
        return None
    if dt.date() == now.date():
        return f"today {dt:%H:%M}"
    if (dt.date() - now.date()).days < 7:
        return f"{dt:%a %H:%M}"
    return f"{dt:%m-%d %H:%M}"


_FIELDS_RE = re.compile(r'^(?:[a-z_]+=(?:"(?:[^"\\]|\\.)*"|\S+)\s+)+')


def event_text(code: str | None, message: str | None) -> str:
    """The readable part of a stored event line ("CODE k=v ... message" → "message").
    The fields stay when there is no message text (e.g. "drive=Blue-1 verdict=ok")."""
    msg = message or ""
    if code and msg.startswith(code + " "):
        msg = msg[len(code) + 1:]
    elif code and msg == code:
        return ""
    m = _FIELDS_RE.match(msg + " ")
    if m and m.end() < len(msg):
        rest = msg[m.end():].strip()
        if rest:
            return rest
    return msg


def _nat_key(s) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s or ""))]


_LUN_NAME_RE = re.compile(r"^(.*) lun (\d+)$")
_PORT_NAME_RE = re.compile(r"^(.*)\.(\d+)$")


def bay_numbers(names) -> dict[str, int] | None:
    """Bay positions 1-4 read from the bay names themselves, when they allow it: the
    dock's bays are the ports 1-4 of one internal hub ("usb 2-1.1" .. "usb 2-1.4") or
    the LUNs 0-3 of one bridge ("usb 2-1", "usb 2-1 lun 1" ..). Then a bay keeps its
    number whatever else is in the dock. None when the names do not follow either
    pattern (the caller falls back to the remembered names in sorted order)."""
    names = [n for n in names if n]
    if not names:
        return None
    parsed = {}
    for n in names:
        m = _LUN_NAME_RE.match(n)
        if m:
            parsed[n] = (m.group(1), int(m.group(2)) + 1)
        elif any(o.startswith(n + " lun ") for o in names):
            parsed[n] = (n, 1)
        else:
            m = _PORT_NAME_RE.match(n)
            if not m:
                return None
            parsed[n] = (m.group(1), int(m.group(2)))
    prefixes = {p for p, _ in parsed.values()}
    nums = [k for _, k in parsed.values()]
    if len(prefixes) != 1 or len(set(nums)) != len(nums) or not all(1 <= k <= BAYS for k in nums):
        return None
    return {n: k for n, (_, k) in parsed.items()}


BAY_STATE_KEY = "dock_bay_names"


def _remembered_bays(present: set[str]) -> list[str]:
    """Every bay name seen in the dock (kept in app_state, newest last, at most 8), so a
    bay keeps its place after the drive in it is removed."""
    from app.models import get_state, set_state
    try:
        known = [str(n) for n in json.loads(get_state(BAY_STATE_KEY) or "[]") if n][-8:]
    except (ValueError, TypeError):
        known = []
    new = [n for n in sorted(present, key=_nat_key) if n not in known]
    if new:
        known = (known + new)[-8:]
        set_state(BAY_STATE_KEY, json.dumps(known))
    return known


# ── Snapshot ───────────────────────────────────────────────────────────────

JOB_STATE = {
    "sync": "copying",
    "scrub": "scrubbing (re-verifying files)",
    "verify_restore": "verifying (test restore)",
    "restore": "restoring from this drive",
    "fsck": "fsck (checking filesystem)",
    "repair": "repairing (fsck)",
    "initialize": "initializing",
    "eject": "ejecting",
    "keys": "checking keys",
    "encrypt": "encrypting",
    "rekey": "new master key",
    "erase": "crypto-erasing",
}

KIND_TEXT = {
    "blank": ("blank SSD — not initialized", C_GREY),
    "foreign": ("foreign disk — ignored", C_GREY),
    "outside_dock": ("not on the pinned dock — ignored", C_GREY),
    "conflict": ("IDENTITY CONFLICT", C_RED),
    "duplicate": ("DUPLICATE DRIVE — not used", C_RED),
    "adoptable": ("unregistered 321Backup drive", C_YELLOW),
    "unrecognized": ("marker unreadable — not used", C_YELLOW),
}
KIND_NOTE = {
    "blank": "Initialize it on the web page.",
    "foreign": "Has a filesystem 321Backup did not make.",
    "outside_dock": "Not on the pinned dock.",
    "conflict": "Not used until confirmed on the web page.",
    "duplicate": "Remove the copy from the dock.",
    "adoptable": "Adopt it on the web page.",
    "unrecognized": "It is not used.",
}


def _copy_night(job_id: int) -> str | None:
    """The night a running sync is copying (from its newest "copying <night>" log line)."""
    from app.models import JobLog
    rows = (JobLog.query.filter(JobLog.job_id == job_id, JobLog.message.like("copying %"))
            .order_by(JobLog.id.desc()).limit(1).all())
    if rows:
        m = re.match(r"copying (\d{4}-\d{2}-\d{2})", rows[0].message or "")
        if m:
            return m.group(1)
    return None


def _drive_errors(drive: dict) -> list[str]:
    """Problems of one drive that need a person, newest/most important first."""
    from app.models import Job
    out = []
    if drive.get("unsafe_removal_at"):
        out.append("removed too early: " + (drive.get("unsafe_removal_detail") or "in use"))
    if drive.get("fsck_problem"):
        out.append(drive["fsck_problem"])
    last = (Job.query.filter(Job.drive_id == drive["id"],
                             Job.status.in_(("ok", "warning", "failed", "cancelled")))
            .order_by(Job.id.desc()).first())
    if last is not None and last.status == "failed":
        out.append(f"{last.kind} #{last.id} failed: {last.summary or 'see the job page'}")
    smart = drive.get("smart") or {}
    if smart.get("error"):
        out.append("SMART: " + smart["error"])
    return out


def _smart(sm: dict | None) -> dict | None:
    if not sm:
        return None
    return {"verdict": sm.get("verdict"), "wear": sm.get("wear_pct_used"), "temp": sm.get("temp_c"),
            "error": sm.get("error")}


def _time_left(summary) -> str | None:
    """'1 h 10 min left' from a running encryption's live status line."""
    for part in str(summary or "").split(" · "):
        if part.endswith(" left"):
            return part.removeprefix("about ")
    return None


def _bay_from_device(dev: dict, current_job: dict | None, queued: list[dict],
                     identify: dict | None, suggested_id: int | None) -> dict:
    drive = dev.get("drive") or None
    kind = dev.get("kind") or "blank"
    b = {
        "bay": dev.get("bay"), "kind": kind, "dev_path": dev.get("dev_path"),
        "model": dev.get("model") or "", "serial": dev.get("serial") or "",
        "size_bytes": dev.get("size_bytes"),
        "safe": bool(dev.get("safe_to_remove")), "busy": bool(dev.get("busy")),
        "mounted": bool(dev.get("mounted")),
        "identifying": bool(dev.get("identifying")),
        "identify_left": (identify or {}).get("seconds_left") if dev.get("identifying") else None,
        "name": None, "claims": dev.get("drive_name") if kind in ("conflict", "duplicate") else None,
        "state": "idle", "state_kind": "idle", "progress": None,
        "newest_night": None, "oldest_night": None, "night_count": None, "free_bytes": None,
        "used_bytes": None, "reserve_bytes": None, "reserve_percent": None, "capacity_bytes": None,
        "smart": _smart(dev.get("smart")), "errors": [], "suggested": False,
    }
    if kind == "adoptable" and dev.get("marker_name"):
        b["claims"] = dev.get("marker_name")
    if drive and kind == "drive":
        b.update(name=drive.get("name"), newest_night=drive.get("newest_night"),
                 oldest_night=drive.get("oldest_night"),
                 night_count=drive.get("night_count"), free_bytes=drive.get("free_bytes"),
                 used_bytes=drive.get("used_bytes"), reserve_bytes=drive.get("reserve_bytes"),
                 reserve_percent=drive.get("reserve_percent"),
                 capacity_bytes=drive.get("capacity_bytes") or dev.get("size_bytes"),
                 suggested=drive.get("id") == suggested_id and suggested_id is not None)
        b["smart"] = _smart(drive.get("smart")) or b["smart"]
        b["errors"] = _drive_errors(drive)
        if current_job and current_job.get("drive_id") == drive.get("id"):
            label = JOB_STATE.get(current_job.get("kind"), current_job.get("kind") or "working")
            if current_job.get("kind") == "sync":
                night = _copy_night(current_job["id"]) or current_job.get("night")
                if night:
                    label = f"copying {night}"
            elif current_job.get("kind") in ("encrypt", "rekey"):
                left = _time_left(current_job.get("summary"))
                if left:
                    label = f"{label}, {left}"
            b.update(state=label, state_kind="job", progress=int(current_job.get("progress") or 0))
        else:
            waiting = [j for j in queued if j.get("drive_id") == drive.get("id")]
            if waiting:
                b.update(state=f"waiting: {waiting[0].get('kind')} queued", state_kind="queued")
            elif b["mounted"]:
                b.update(state="mounted (in use)", state_kind="mounted")
    elif b["mounted"]:
        b.update(state="mounted (in use)", state_kind="mounted")
    return b


def build_snapshot(app) -> dict:
    """Everything the readout shows. Needs an app context. Never raises for one broken
    part: like /api/status, each part fails into ``errors``."""
    from app import db
    from app.models import Drive, Event
    from app.routes.api import build_status

    now = datetime.now().astimezone()
    st = build_status()
    errors = dict(st.get("errors") or {})

    def part(name, fn, default=None):
        try:
            return fn()
        except Exception as exc:
            db.session.rollback()
            logger.warning("status readout: %s failed: %s", name, exc, exc_info=True)
            errors[name] = f"{type(exc).__name__}: {exc}"
            return default

    def take():
        from app.services import take as take_mod
        return take_mod.suggest(app)

    sug = part("take", take, {}) or {}
    suggested_id = (sug.get("drive") or {}).get("id")

    # Health: the same ok/DOWN as the dashboard banner and Uptime Kuma; WARN when the
    # page shows warnings (alerts) but nothing is DOWN.
    h = st.get("health") or {}
    alerts = st.get("alerts") or []
    if not h:
        level = "down" if errors.get("health") else "warn"
    elif not h.get("ok"):
        level = "down"
    elif alerts:
        level = "warn"
    else:
        level = "ok"

    cur = st.get("current_job")
    queued = st.get("queued_jobs") or []
    ident = st.get("identify")
    devices = st.get("devices") or []

    def bays():
        made = [_bay_from_device(d, cur, queued, ident, suggested_id) for d in devices]
        # Positions 1-4. Best: the number in the bay's own USB name (hub port 1-4 or LUN
        # 0-3), so a bay never moves. Else the sorted names of the bays seen in this dock
        # (remembered, plus those registered drives were last seen in); when more than
        # four names are known (the dock moved to another port), only the bays in use.
        known = {b["bay"] for b in made if b["bay"] and b.get("kind") != "outside_dock"}
        hist = {d.bay for d in Drive.query.filter(Drive.bay.isnot(None)).all() if d.bay}
        remembered = set(_remembered_bays(known))
        nums = bay_numbers(known | remembered | hist) or bay_numbers(known | remembered) or bay_numbers(known)
        if nums:
            names = [None] * BAYS
            for n, k in nums.items():
                names[k - 1] = n
        else:
            names = sorted(known | remembered | hist, key=_nat_key)
            if len(names) > BAYS:
                names = sorted(known | remembered, key=_nat_key)
            if len(names) > BAYS:
                names = sorted(known, key=_nat_key)
        slots: list = [None] * BAYS
        extra = []
        by_name = {n: i for i, n in enumerate(names[:BAYS]) if n}
        rest = []
        for b in made:
            i = by_name.get(b["bay"]) if b["bay"] else None
            if i is not None and slots[i] is None:
                slots[i] = b
            else:
                rest.append(b)
        for b in rest:
            free = next((i for i in range(BAYS) if slots[i] is None and (i >= len(names) or not names[i])),
                        None)
            if free is not None:
                slots[free] = b
            else:
                extra.append(b)
        out = []
        for i in range(BAYS):
            b = slots[i] or {"kind": "empty", "bay": names[i] if i < len(names) and names[i] else None}
            b["pos"] = i + 1
            out.append(b)
        for j, b in enumerate(extra[:MAX_EXTRA]):
            b["pos"] = BAYS + j + 1
        return out, extra[:MAX_EXTRA]

    slots, extra = part("bays", bays, ([{"kind": "empty", "bay": None, "pos": i + 1} for i in range(BAYS)], []))

    def offsite():
        today = date.today()
        rows = []
        # Not an erased drive's kept record (re-initialized under another name: no filesystem).
        for d in (Drive.query.filter(Drive.present.is_(False), Drive.fs_uuid.isnot(None))
                  .order_by(Drive.name).all()):
            dd = d.to_dict()
            nn = dd.get("newest_night")
            days = (today - date.fromisoformat(nn)).days if nn else None
            rows.append({"name": d.name, "newest_night": nn, "days": days})
        return rows

    def events():
        rows = Event.query.order_by(Event.id.desc()).limit(MAX_EVENTS).all()
        out = []
        for e in rows:
            msg = event_text(e.code, e.message)
            ts = _local(e.ts)
            out.append({"time": f"{ts:%m-%d %H:%M}" if ts else "?", "level": (e.level or "INFO").upper(),
                        "code": clean(e.code or ""), "message": clean(msg)})
        return out

    nr = st.get("next_runs") or {}
    hold = st.get("hold") or {}
    snap = {
        "version": clean(app.config.get("APP_VERSION") or ""),
        "hostname": clean(socket.gethostname()),
        "clock": f"{now:%H:%M:%S}",
        "date": f"{now:%Y-%m-%d}",
        "health": {"level": level, "message": clean((h or {}).get("message") or "")},
        "next_sync": _next_run_text(nr.get("daily_sync"), now),
        "next_verify": _next_run_text(nr.get("weekly_verify"), now),
        "hold": {"on": bool(hold.get("on")), "reason": clean(hold.get("reason") or "")},
        "bays": slots,
        "extra": extra,
        "alerts": [{"level": a.get("level"), "short": clean(a.get("short")), "message": clean(a.get("message"))}
                   for a in alerts],
        "events": part("events", events, []),
        "offsite": part("offsite", offsite, []),
        "take": ({"name": clean(sug["drive"].get("name")), "reason": clean(sug.get("reason"))}
                 if sug.get("drive") else {"name": None, "reason": clean(sug.get("reason") or "")}),
        "errors": {k: clean(v) for k, v in errors.items()},
    }
    return snap


def error_snapshot(message: str) -> dict:
    """What viewers see when the snapshot itself cannot be built."""
    now = datetime.now().astimezone()
    return {"version": "", "hostname": clean(socket.gethostname()), "clock": f"{now:%H:%M:%S}",
            "date": f"{now:%Y-%m-%d}", "health": {"level": "down", "message": clean(message)},
            "next_sync": None, "next_verify": None, "hold": {"on": False, "reason": ""},
            "bays": [{"kind": "empty", "bay": None, "pos": i + 1} for i in range(BAYS)], "extra": [],
            "alerts": [{"level": "danger", "short": "status unavailable",
                        "message": "The status could not be read: " + clean(message)}],
            "events": [], "offsite": [], "take": {"name": None, "reason": ""}, "errors": {"snapshot": clean(message)}}


# ── Canvas ─────────────────────────────────────────────────────────────────

class _Canvas:
    """A cols x rows grid of (char, sgr) cells; every char is one cell wide."""

    def __init__(self, cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self.ch = [[" "] * cols for _ in range(rows)]
        self.sg = [[""] * cols for _ in range(rows)]

    def put(self, r: int, c: int, text: str, sgr: str = "", width: int | None = None) -> int:
        if r < 0 or r >= self.rows or c >= self.cols:
            return 0
        if c < 0:
            text, c = text[-c:], 0
        maxw = self.cols - c if width is None else max(0, min(width, self.cols - c))
        text = clean(text)[:maxw]          # every cell one printable character, whatever the caller passed
        row_c, row_s = self.ch[r], self.sg[r]
        for i, ch in enumerate(text):
            row_c[c + i] = ch
            row_s[c + i] = sgr
        return len(text)

    def fill(self, r: int, c: int, w: int, sgr: str, ch: str = " ") -> None:
        self.put(r, c, ch * max(0, w), sgr)

    def lines(self, color: bool = True) -> list[str]:
        out = []
        for r in range(self.rows):
            row_c, row_s = self.ch[r], self.sg[r]
            if not color:
                out.append("".join(row_c))
                continue
            parts = []
            cur = None
            for ch, sgr in zip(row_c, row_s):
                if sgr != cur:
                    parts.append(f"\x1b[0;{sgr}m" if sgr else "\x1b[0m")
                    cur = sgr
                parts.append(ch)
            parts.append("\x1b[0m")
            out.append("".join(parts))
        return out


def _fit(text: str, w: int, g: dict) -> str:
    if w <= 0:
        return ""
    if len(text) <= w:
        return text
    ell = g["ell"]
    return text[: max(0, w - len(ell))] + ell[: w]


def _put_segs(cv: _Canvas, r: int, c: int, w: int, segs, g: dict) -> int:
    """Draw (text, sgr) segments from column c, at most w cells; '…' marks a cut."""
    used = 0
    total = sum(len(t) for t, _ in segs)
    for i, (text, sgr) in enumerate(segs):
        room = w - used
        if room <= 0:
            break
        if total > w and len(text) >= room:
            text = _fit(text, room, g) if len(text) > room else text
        used += cv.put(r, c + used, text[:room], sgr)
    return used


def _box(cv: _Canvas, r: int, c: int, w: int, h: int, sgr: str, g: dict,
         title: str = "", title_sgr: str = C_TITLE) -> None:
    if w < 2 or h < 2:
        return
    cv.put(r, c, g["tl"] + g["h"] * (w - 2) + g["tr"], sgr)
    for i in range(1, h - 1):
        cv.put(r + i, c, g["v"], sgr)
        cv.put(r + i, c + w - 1, g["v"], sgr)
    cv.put(r + h - 1, c, g["bl"] + g["h"] * (w - 2) + g["br"], sgr)
    if title and w > 6:
        cv.put(r, c + 2, " " + _fit(title, w - 6, g) + " ", title_sgr)


def _wrap(text: str, width: int, max_lines: int) -> list[str]:
    """Hard wrap on spaces (long words are split), at most max_lines lines."""
    if width <= 0 or max_lines <= 0:
        return []
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    for wd in words:
        while len(wd) > width:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(wd[:width])
            wd = wd[width:]
        if not cur:
            cur = wd
        elif len(cur) + 1 + len(wd) <= width:
            cur += " " + wd
        else:
            lines.append(cur)
            cur = wd
    if cur or not lines:
        lines.append(cur)
    if len(lines) > max_lines:
        last = " ".join(lines[max_lines - 1:])
        lines = lines[: max_lines - 1] + [last]
    return lines


# ── Pieces shared by both layouts ──────────────────────────────────────────

HEALTH_LABEL = {"ok": (" OK ", C_OK), "warn": (" WARN ", C_WARN), "down": (" DOWN ", C_DOWN)}


def _smart_segs(sm: dict | None, g: dict, a: bool) -> list:
    if not sm or not sm.get("verdict"):
        if sm and sm.get("error"):
            return [("SMART unreadable", C_YELLOW)]
        return [("SMART not read yet", C_GREY)]
    v = sm["verdict"]
    label, sgr = {"ok": ("SMART OK", C_GREEN), "warn": ("SMART WARN", "1;33"),
                  "fail": ("SMART FAIL", C_RED)}.get(v, ("SMART ?", C_GREY))
    parts = [(label, sgr)]
    extra = []
    if sm.get("wear") is not None:
        extra.append(f"wear {sm['wear']}%")
    if sm.get("temp") is not None:
        extra.append(f"{sm['temp']}{g['deg']}")
    if extra:
        parts.append((f" {g['dot']} " + f" {g['dot']} ".join(extra), ""))
    return parts


def _bay_title(b: dict, a: bool) -> str:
    t = f"Bay {b.get('pos')}" if (b.get("pos") or 0) <= BAYS else f"Device {b.get('pos')}"
    if b.get("bay"):
        t += f" {'-' if a else '·'} {clean(b['bay'], a)}"
    return t


def _header(cv: _Canvas, s: dict, g: dict, a: bool, paused: bool, compact: bool) -> None:
    cols = cv.cols
    cv.fill(0, 0, cols, C_BAR)
    left = [(f" 321Backup {clean(s.get('version'), a)} {g['dot']} {clean(s.get('hostname'), a)} ", C_BAR_BOLD)]
    hl, hs = HEALTH_LABEL.get((s.get("health") or {}).get("level"), (" ? ", C_WARN))
    left.append((" HEALTH" + hl if not compact else hl, hs))
    right: list = []
    if paused:
        right.append((" LOG PAUSED ", C_WARN))
        right.append((" ", C_BAR))
    if (s.get("hold") or {}).get("on"):
        right.append((" REFRESH HOLD ", C_WARN))
        right.append((" ", C_BAR))
    optional = []
    if not compact:
        optional.append((f"Next copy {s.get('next_sync') or g['dash']}  ", C_BAR))
        optional.append((f"Next verify {s.get('next_verify') or g['dash']}  ", C_BAR))
    clock = (f"{s.get('clock') or ''} ", C_BAR_BOLD)
    used_left = sum(len(t) for t, _ in left)
    # Drop optional parts (verify first, then copy) until it fits next to the left part.
    while optional and used_left + sum(len(t) for t, _ in right + optional) + len(clock[0]) + 1 > cols:
        optional.pop()
    right = right + optional + [clock]
    rw = sum(len(t) for t, _ in right)
    if used_left + rw > cols:
        right = [clock] if used_left + len(clock[0]) <= cols else []
        rw = sum(len(t) for t, _ in right)
    x = _put_segs(cv, 0, 0, cols - rw, left, g)
    msg = clean((s.get("health") or {}).get("message"), a)
    room = cols - rw - x - 2
    if msg and room > 8 and not compact:
        cv.put(0, x + 1, _fit(msg, room, g), C_BAR)
    _put_segs(cv, 0, cols - rw, rw, right, g)


def _keybar(cv: _Canvas, s: dict, g: dict, a: bool, paused: bool, wrap: bool, log: str = "small") -> None:
    r = cv.rows - 1
    segs = [("q", C_TITLE), (" Quit ", C_KEY), (" ", ""), ("l", C_TITLE), (f" Log: {log} ", C_KEY)]
    if log != "off":
        segs += [(" ", ""), ("p", C_TITLE), (" Resume " if paused else " Pause ", C_KEY)]
    if log == "big":
        segs += [(" ", ""), ("w", C_TITLE), (" Wrap: on " if wrap else " Wrap: off ", C_KEY)]
    segs.append(("  ", ""))
    x = _put_segs(cv, r, 0, cv.cols, segs, g)
    off = s.get("offsite") or []
    if off and cv.cols - x > 12:
        items = []
        for o in off:
            nn = o.get("newest_night")
            if nn:
                age = o.get("days")
                age_t = f", {age} day{'s' if age != 1 else ''}" if age is not None else ""
                items.append(f"{clean(o.get('name'), a)} (newest {nn[5:]}{age_t})")
            else:
                items.append(f"{clean(o.get('name'), a)} (no nights)")
        text = "Offsite: " + f" {g['dot']} ".join(items)
        cv.put(r, x, _fit(text, cv.cols - x - 1, g), C_GREY)


def _event_lines(e: dict, width: int, wrap: bool, a: bool) -> list[list]:
    lvl = (e.get("level") or "INFO").upper()
    sgr = C_LEVEL.get(lvl, "")
    tag = {"WARNING": "WARN"}.get(lvl, lvl)[:5].ljust(5)
    time_t = clean(e.get("time"), a)
    code = clean(e.get("code"), a)
    msg = clean(e.get("message"), a)
    head = [(time_t + " ", C_GREY), (tag + " ", sgr), (code + " " if code else "", sgr)]
    msg_sgr = "" if lvl == "INFO" else sgr
    if not wrap:
        return [head + [(msg, msg_sgr)]]
    indent = len(time_t) + 1
    first_room = width - sum(len(t) for t, _ in head)
    if first_room < 8:
        return [head + [(msg, msg_sgr)]]
    chunks = _wrap(msg, first_room, 2)
    rest = msg[len(chunks[0]):].lstrip() if len(chunks) > 1 else ""
    lines = [head + [(chunks[0] if chunks else "", msg_sgr)]]
    if rest:
        for ch in _wrap(rest, width - indent, 3):
            lines.append([(" " * indent, ""), (ch, msg_sgr)])
    return lines


def _alert_lines(s: dict, width: int, wrap: bool, a: bool) -> list[list]:
    out = []
    for al in s.get("alerts") or []:
        sgr = C_RED if al.get("level") == "danger" else C_YELLOW
        text = clean(al.get("message") or al.get("short"), a)
        mark = "! " if al.get("level") == "danger" else "* "
        if wrap:
            parts = _wrap(text, width - 2, 3)
            out.append([(mark, sgr), (parts[0], sgr)])
            out.extend([[("  ", ""), (p, sgr)] for p in parts[1:]])
        else:
            out.append([(mark, sgr), (text, sgr)])
    for name, err in (s.get("errors") or {}).items():
        out.append([("? ", C_YELLOW), (f"status part '{clean(name, a)}' failed: {clean(err, a)}", C_YELLOW)])
    return out


# ── Bay box ────────────────────────────────────────────────────────────────

def _badge(b: dict) -> tuple:
    """(text, sgr[, second line]). Green is kept for the drive to take, so it stands out:
    the other safe drives are blue, busy ones red."""
    if b.get("safe") and b.get("suggested"):
        return "TAKE THIS ONE", C_TAKE, "SAFE TO REMOVE"
    if b.get("safe"):
        return "SAFE TO REMOVE", C_SAFE
    return "DO NOT REMOVE", C_DOWN


def _bay_content(b: dict, iw: int, g: dict, a: bool) -> list[dict]:
    """Content lines of one bay box: {prio, segs | badge}. Lower prio is dropped first."""
    kind = b.get("kind")
    L: list[dict] = []

    def add(prio, segs, **kw):
        L.append({"prio": prio, "segs": segs, **kw})

    def add_wrapped(prio, text, sgr, label=""):
        """One line when it fits, else up to two (narrow boxes: four bays in a row); the
        second line is dropped before other content when the box is short."""
        if len(label) + len(text) <= iw:
            add(prio, ([(label, C_GREY)] if label else []) + [(text, sgr)])
            return
        parts = _wrap(text, max(4, iw - len(label)), 2)
        add(prio, ([(label, C_GREY)] if label else []) + [(parts[0], sgr)])
        for p in parts[1:]:
            add(max(1, prio - 3), [(" " * len(label), ""), (p, sgr)])

    if kind == "empty":
        return [{"prio": 9, "segs": [("empty", C_GREY)], "center": True, "vcenter": True}]
    if kind == "drive":
        add(9, [(clean(b.get("name"), a) or "?", C_NAME)],
            take=bool(b.get("suggested")))
    else:
        text, sgr = KIND_TEXT.get(kind, (clean(kind, a), C_GREY))
        add_wrapped(9, clean(text, a), sgr)
        if b.get("claims"):
            add(7, [("claims to be " if kind != "adoptable" else "marker name ", C_GREY),
                    (clean(b["claims"], a), C_NAME if kind == "adoptable" else C_RED)])
    meta = [clean(x, a) for x in (b.get("model"), b.get("serial")) if x]
    if kind != "drive" and b.get("size_bytes"):
        meta.append(fmt_bytes(b.get("size_bytes")))
    if meta:
        add(2, [(f" {g['dot']} ".join(meta), C_GREY)])
    L.append({"prio": 10, "badge": _badge(b)})
    if kind == "drive":
        sk = b.get("state_kind")
        sgr = C_CYAN if sk in ("job", "queued") else ("33" if sk == "mounted" else "")
        add_wrapped(8, clean(b.get("state") or "idle", a), sgr, "State  ")
        if b.get("progress") is not None and sk == "job":
            pct = max(0, min(100, int(b.get("progress") or 0)))
            bw = max(4, iw - 12)
            n = round(bw * pct / 100)
            add(7, [("Job    ", C_GREY), (g["full"] * n, C_CYAN), (g["empty"] * (bw - n), C_GREY),
                    (f" {pct:3d}%", C_CYAN)])
        count = b.get("night_count")
        newest = b.get("newest_night") or g["dash"]
        nights = f"  ({count} night{'s' if count != 1 else ''})" if count is not None else ""
        if 7 + len(f"{newest}{nights}") > iw and count is not None:
            nights = f" ({count})"
        add(6, [("Newest ", C_GREY), (f"{newest}{nights}", "")])
        if b.get("oldest_night") and b.get("oldest_night") != b.get("newest_night"):
            add(5, [("Oldest ", C_GREY), (str(b["oldest_night"]), "")])
        if b.get("capacity_bytes"):
            for prio, segs in _capacity_lines(b, iw, g):
                add(prio, segs)
        sm = _smart_segs(b.get("smart"), g, a)
        sep = f" {g['dot']} "
        if sum(len(t) for t, _ in sm) > iw and len(sm) > 1 and \
                len(sm[0][0]) + len(sm[1][0]) - len(sep) + 1 <= iw:
            # a little tight: "SMART OK wear 1% · 30°C"
            add(5, [sm[0], (" " + sm[1][0][len(sep):], "")])
        elif sum(len(t) for t, _ in sm) > iw and len(sm) > 1:
            # narrow box: "SMART OK · wear 1%" and the temperature on the next line
            bits = [x for x in sm[1][0].split(sep) if x]
            add(5, [sm[0], (sep + bits[0], "")])
            if bits[1:]:
                add(2, [(" " * len(sm[0][0]) + sep + sep.join(bits[1:]), "")])
        else:
            add(5, sm)
    else:
        if b.get("smart") and b["smart"].get("verdict"):
            add(4, _smart_segs(b.get("smart"), g, a))
        if b.get("state_kind") == "mounted":
            add(6, [("State  ", C_GREY), ("mounted (in use)", "33")])
        note = KIND_NOTE.get(kind)
        if note:
            add_wrapped(3, note, C_GREY)
    if b.get("identifying"):
        left = b.get("identify_left")
        add_wrapped(8, f"{g['mark']} IDENTIFY: light blinking" + (f", {left}s" if left is not None else ""),
                    C_BLINK)
    for i, e in enumerate(b.get("errors") or []):
        for j, part in enumerate(_wrap(clean(e, a), iw, 2)):
            add(6 - i if j == 0 else 1, [(part, C_RED)])
    return L


def capacity_split(b: dict) -> dict | None:
    """used / free-for-backups / reserve in bytes, as the web dashboard's capacity bar."""
    cap = b.get("capacity_bytes") or 0
    free = b.get("free_bytes")
    if not cap or free is None:
        return None
    free = max(0, int(free))
    used = b.get("used_bytes")
    used = max(0, int(used)) if used is not None else max(0, cap - free)
    reserve = min(max(0, int(b.get("reserve_bytes") or 0)), free)
    return {"cap": int(cap), "used": used, "usable": max(0, free - reserve), "reserve": reserve}


def bar_cells(sp: dict, width: int) -> tuple[int, int, int]:
    """Cells for used, free and reserve; a non-zero reserve or used part gets at least one."""
    cap = sp["cap"]
    nu = round(width * sp["used"] / cap)
    nr = round(width * sp["reserve"] / cap)
    if sp["used"] and nu == 0:
        nu = 1
    if sp["reserve"] and nr == 0:
        nr = 1
    nu, nr = min(nu, width), min(nr, max(0, width - min(nu, width)))
    return nu, max(0, width - nu - nr), nr


def _capacity_lines(b: dict, iw: int, g: dict) -> list[tuple[int, list]]:
    sp = capacity_split(b)
    if sp is None:
        t = f"not measured yet ({fmt_bytes(b.get('capacity_bytes'))})"
        if 7 + len(t) > iw:
            t = "not measured yet"
        return [(4, [("Space  ", C_GREY), (t, "")])]
    pct = max(0, min(100, round(100 * sp["used"] / sp["cap"])))
    bw = max(4, iw - 12)                  # "Space  " + bar + " 100%"
    nu, nf, nr = bar_cells(sp, bw)
    bar = [("Space  ", C_GREY), (g["full"] * nu, C_CYAN), (g["free"] * nf, C_GREEN),
           (g["rsv"] * nr, C_YELLOW), (f" {pct:3d}%", C_CYAN)]
    rp = b.get("reserve_percent")
    rsv = f"{rp}%" if rp is not None else None

    def legend(fmt, sep):
        segs = [("used ", C_GREY), (fmt(sp["used"]), C_CYAN), (sep + "free ", C_GREY),
                (fmt(sp["usable"]), C_GREEN), (sep + "rsv ", C_GREY), (rsv or fmt(sp["reserve"]), C_YELLOW)]
        return segs, sum(len(t) for t, _ in segs)

    segs, n = legend(fmt_bytes, "  ")
    if n + len(f"  of {fmt_bytes(sp['cap'])}") <= iw:
        segs.append((f"  of {fmt_bytes(sp['cap'])}", C_GREY))
    elif n > iw:
        segs, n = legend(fmt_short, "  ")
        if n > iw:
            segs, n = legend(fmt_short, " ")
        if n > iw:                        # the reserve is still the yellow end of the bar
            segs = segs[:4]
    return [(5, bar), (4, segs)]


def _draw_bay(cv: _Canvas, r: int, c: int, w: int, h: int, b: dict, g: dict, a: bool) -> None:
    kind = b.get("kind")
    if kind == "empty":
        border = C_GREY
    elif not b.get("safe"):
        border = C_RED
    elif kind == "drive" and b.get("suggested"):
        border = "1;32"
    elif kind == "drive":
        border = "34"
    elif kind in ("conflict", "duplicate"):
        border = C_RED
    elif kind in ("adoptable", "unrecognized"):
        border = C_YELLOW
    else:
        border = "37"
    title_sgr = C_GREY if kind == "empty" else C_TITLE
    _box(cv, r, c, w, h, border, g, _bay_title(b, a), title_sgr)
    iw, ih = w - 4, h - 2
    if iw < 4 or ih < 1:
        return
    if kind != "empty" and iw >= TWO_COL_MIN_W and ih < TWO_COL_MAX_H:
        _draw_bay_two_columns(cv, r + 1, c + 2, iw, ih, b, g, a)
        return
    _draw_lines(cv, r + 1, c + 2, iw, ih, _bay_content(b, iw, g, a), g)


def _drop_to_fit(lines: list[dict], ih: int) -> list[dict]:
    lines = list(lines)
    while len(lines) > ih:
        drop = min(range(len(lines)), key=lambda i: (lines[i]["prio"], -i))
        lines.pop(drop)
    return lines


def _put_line(cv: _Canvas, row: int, x: int, iw: int, ln: dict, g: dict) -> None:
    segs = ln["segs"]
    if ln.get("center"):
        t = segs[0][0]
        cv.put(row, x + max(0, (iw - len(t)) // 2), t[:iw], segs[0][1])
    elif ln.get("take"):
        tag = " TAKE THIS ONE " if iw >= 30 else " TAKE "
        _put_segs(cv, row, x, max(1, iw - len(tag) - 1), segs, g)
        cv.put(row, x + iw - len(tag), tag, C_TAKE)
    else:
        _put_segs(cv, row, x, iw, segs, g)


def _spread(text: str, width: int) -> str:
    """Letter-spaced when it fits ("S A F E   T O   R E M O V E"), else wider word gaps,
    else as is."""
    wide = "   ".join(" ".join(w) for w in text.split(" "))
    if len(wide) + 4 <= width:
        return wide
    roomy = "  ".join(text.split(" "))
    if len(roomy) + 2 <= width:
        return roomy
    return text


BADGE_TEXTS = ("TAKE THIS ONE", "SAFE TO REMOVE", "DO NOT REMOVE")


def unspread(text: str) -> str:
    """The badge words as plain text again (for searching a rendered screen)."""
    for t in BADGE_TEXTS:
        text = text.replace("   ".join(" ".join(w) for w in t.split(" ")), t)
        text = text.replace("  ".join(t.split(" ")), t)
    return text


def _put_badge(cv: _Canvas, row: int, x: int, iw: int, n: int, badge) -> None:
    """The SAFE / TAKE / DO NOT REMOVE badge in an area of n rows: a slim band (text plus
    one row above and below), centred in that area, the text spaced out to fill it."""
    text, sgr = badge[0], badge[1]
    sub = badge[2] if len(badge) > 2 else None
    texts = [text, sub] if sub else [text]
    if sub and n < 2:
        texts = [f"{text} - {sub}" if len(text) + 3 + len(sub) <= iw else text]
    # padding rows above and below the text only when both fit, so it stays centred
    band = len(texts) + 2 if n >= len(texts) + 2 else min(n, len(texts))
    texts = texts[:band]
    top = row + (n - band) // 2
    for k in range(band):
        cv.fill(top + k, x, iw, sgr)
    t0 = top + (band - len(texts)) // 2
    for k, t in enumerate(texts):
        t = _spread(t, iw)
        cv.put(t0 + k, x + max(0, (iw - len(t)) // 2), t[:iw], sgr)


def _draw_lines(cv: _Canvas, top: int, x: int, iw: int, ih: int, lines: list[dict], g: dict) -> None:
    """One column of bay content (inner area at top/x, iw x ih)."""
    lines = _drop_to_fit(lines, ih)
    spare = ih - len(lines)
    # The badge grows with the box: 1 line, 3 lines (+ a blank line around), or 5.
    grow = 4 if spare >= 8 and ih >= 20 else (2 if spare >= 4 and ih >= 10 else 0)
    big = grow > 0
    # Tall boxes: the badge goes to the same row in every box (about a third of the way
    # down) instead of right under the name, so the badges line up.
    bi = next((i for i, ln in enumerate(lines) if "badge" in ln), None)
    # a two-line badge (TAKE THIS ONE / SAFE TO REMOVE) gets one more row when there is
    # room, so it keeps a padding row above and below like the others
    two = bi is not None and len(lines[bi]["badge"]) > 2
    extra = 1 if two and grow >= 2 and spare - grow - 2 >= 1 else 0
    n_badge = 1 + grow + extra + (2 if big else 0)
    pad = 0
    if bi is not None and ih >= 16:
        pre, post = bi, len(lines) - bi - 1
        want = max(0, round((ih - n_badge) * 0.3))
        pad = max(0, min(want - pre, ih - pre - n_badge - post))
    row = top
    if len(lines) == 1 and lines[0].get("vcenter"):
        row = top + (ih - 1) // 2
    for ln in lines:
        if "badge" in ln:
            row += pad + (1 if big else 0)
            _put_badge(cv, row, x, iw, 1 + grow + extra, ln["badge"])
            row += 1 + grow + extra + (1 if big else 0)
            continue
        _put_line(cv, row, x, iw, ln, g)
        row += 1


def _draw_bay_two_columns(cv: _Canvas, top: int, x: int, iw: int, ih: int, b: dict, g: dict, a: bool) -> None:
    """Wide, short box (2x2 on a wall strip): name and a big badge on the left, the
    details (state, nights, space, SMART, errors) on the right."""
    lw = max(16, iw * 2 // 5)
    rw = iw - lw - 3
    left = _bay_content(b, lw, g, a)
    bi = next(i for i, ln in enumerate(left) if "badge" in ln)
    head = [ln for ln in left[:bi] if ln["prio"] >= 4][: max(0, ih - 1)]
    badge = left[bi]["badge"]
    right_all = _bay_content(b, rw, g, a)
    rbi = next(i for i, ln in enumerate(right_all) if "badge" in ln)
    # the right column also gets the low-priority head lines (model · serial, claims)
    right = [ln for ln in right_all[:rbi] if ln["prio"] < 4] + right_all[rbi + 1:]
    for i, ln in enumerate(head):
        _put_line(cv, top + i, x, lw, ln, g)
    room = ih - len(head)
    n = max(1, min(7, room - (2 if room >= 5 else (1 if room >= 3 else 0))))
    start = top + len(head) + max(0, (room - n) // 2) if room > n else top + len(head)
    _put_badge(cv, start, x, lw, n, badge)
    for k in range(ih):
        cv.put(top + k, x + lw + 1, g["v"], C_GREY)
    _draw_lines(cv, top, x + lw + 3, rw, ih, right, g)


# ── Layouts ────────────────────────────────────────────────────────────────

def _full(cv: _Canvas, s: dict, g: dict, a: bool, wrap: bool) -> None:
    cols, rows = cv.cols, cv.rows
    top, body_h = 1, rows - 2
    lw_total = cols * 3 // 5
    extra = s.get("extra") or []
    e_rows = 0
    if extra:
        e_rows = min(len(extra), max(1, body_h // 6)) + 1
    grid_h = body_h - e_rows
    th = grid_h // 2
    bh = grid_h - th
    lw = lw_total // 2
    rw = lw_total - lw
    bays = (s.get("bays") or [])[:BAYS]
    while len(bays) < BAYS:
        bays.append({"kind": "empty", "bay": None, "pos": len(bays) + 1})
    _draw_bay(cv, top, 0, lw, th, bays[0], g, a)
    _draw_bay(cv, top, lw, rw, th, bays[1], g, a)
    _draw_bay(cv, top + th, 0, lw, bh, bays[2], g, a)
    _draw_bay(cv, top + th, lw, rw, bh, bays[3], g, a)
    if e_rows:
        r = top + grid_h
        cv.put(r, 1, _fit(f"Also connected ({len(extra)}):", lw_total - 2, g), C_TITLE)
        shown = extra[: e_rows - 1]
        for i, b in enumerate(shown):
            last = i == len(shown) - 1 and len(extra) > len(shown)
            if last:
                cv.put(r + 1 + i, 2, f"+{len(extra) - i} more", C_GREY)
                break
            _compact_bay_line(cv, r + 1 + i, 2, lw_total - 3, b, g, a)

    # Right: alerts on top, log below.
    x0 = lw_total
    w = cols - x0
    inner = w - 4
    al = _alert_lines(s, inner, True, a)
    cap = max(3, body_h * 2 // 5)
    ah = max(3, min(len(al) + 2, cap))
    n_al = len([1 for x in s.get("alerts") or []])
    title = f"Alerts ({n_al})" if n_al else "Alerts"
    border = C_RED if any(x.get("level") == "danger" for x in s.get("alerts") or []) else (
        C_YELLOW if al else C_GREEN)
    _box(cv, top, x0, w, ah, border, g, title)
    if not al:
        cv.put(top + 1, x0 + 2, _fit("No alerts. Everything is fine.", inner, g), C_GREEN)
    else:
        room = ah - 2
        for i, segs in enumerate(al[:room]):
            if i == room - 1 and len(al) > room:
                cv.put(top + 1 + i, x0 + 2, _fit(f"+{len(al) - i} more line(s) — see the web page", inner, g),
                       C_GREY)
                break
            _put_segs(cv, top + 1 + i, x0 + 2, inner, segs, g)
    lr = top + ah
    lh = body_h - ah
    if lh >= 3:
        _box(cv, lr, x0, w, lh, "37", g, "Log (newest first)")
        row = lr + 1
        end = lr + lh - 1
        for e in s.get("events") or []:
            if row >= end:
                break
            for segs in _event_lines(e, inner, wrap, a):
                if row >= end:
                    break
                _put_segs(cv, row, x0 + 2, inner, segs, g)
                row += 1
        if not s.get("events"):
            cv.put(lr + 1, x0 + 2, _fit("No events yet.", inner, g), C_GREY)


def _bays(cv: _Canvas, s: dict, g: dict, a: bool, log_lines: int) -> None:
    """Bay boxes first: the four bays 2x2 over the full width, then alerts (up to 3
    lines) and a few log lines along the bottom."""
    cols, rows = cv.cols, cv.rows
    top, end = 1, rows - 1                      # header above, key bar on the last row
    bays = (s.get("bays") or [])[:BAYS]
    while len(bays) < BAYS:
        bays.append({"kind": "empty", "bay": None, "pos": len(bays) + 1})
    extra = s.get("extra") or []
    al = _alert_lines(s, cols - 1, False, a)
    events = s.get("events") or []
    min_grid = 12                              # 2x2: each box keeps name, badge and the main details
    n_al = max(1, min(len(al), 3))
    n_ex = 1 if extra else 0
    n_log = min(log_lines, len(events)) if log_lines else 0
    while end - top - (n_al + n_ex + (n_log + 1 if n_log else 0)) < min_grid:
        if n_log:
            n_log -= 1
        elif n_ex:
            n_ex = 0
        elif n_al > 1:
            n_al -= 1
        else:
            break
    bottom = n_al + n_ex + (n_log + 1 if n_log else 0)
    grid_h = end - top - bottom
    lw, th = cols // 2, grid_h // 2
    for i, b in enumerate(bays):
        x, y = (i % 2) * lw, top + (i // 2) * th
        _draw_bay(cv, y, x, (cols - lw) if i % 2 else lw, (grid_h - th) if i // 2 else th, b, g, a)
    r = top + grid_h
    if n_ex:
        items = []
        for b in extra:
            name = clean(b.get("name") or KIND_TEXT.get(b.get("kind"), (b.get("kind") or "?", ""))[0], a)
            items.append(f"{b.get('pos') or '?'} {name} ({'safe' if b.get('safe') else 'IN USE'})")
        cv.put(r, 1, _fit(f"Also connected ({len(extra)}): " + f" {g['dot']} ".join(items), cols - 2, g),
               C_TITLE)
        r += 1
    if al:
        for i, segs in enumerate(al[:n_al]):
            if i == n_al - 1 and len(al) > n_al:
                cv.put(r, 1, _fit(f"+{len(al) - i} more alerts {g['dash']} see the web page", cols - 2, g), C_YELLOW)
            else:
                _put_segs(cv, r, 1, cols - 2, segs, g)
            r += 1
    else:
        cv.put(r, 1, _fit("No alerts. Everything is fine.", cols - 2, g), C_GREEN)
        r += 1
    if n_log:
        cv.put(r, 0, (g["h"] * 2 + " Log " + g["h"] * cols)[:cols], C_GREY)
        r += 1
        for e in events[:n_log]:
            _put_segs(cv, r, 1, cols - 2, _event_lines(e, cols - 2, False, a)[0], g)
            r += 1


def _compact_bay_line(cv: _Canvas, r: int, c: int, w: int, b: dict, g: dict, a: bool) -> None:
    kind = b.get("kind")
    pos = b.get("pos")
    segs: list = [(f"{pos} ", C_TITLE)]
    if kind == "empty":
        segs.append(("empty", C_GREY))
        _put_segs(cv, r, c, w, segs, g)
        return
    if kind == "drive":
        segs.append((clean(b.get("name"), a).ljust(12), C_NAME))
    else:
        text, sgr = KIND_TEXT.get(kind, (kind, C_GREY))
        segs.append((clean(text, a), sgr))
    segs.append((" ", ""))
    badge = _badge(b)
    text, sgr = (badge[2], badge[1]) if len(badge) > 2 else badge   # TAKE has its own tag below
    segs.append((f" {text} ", sgr))
    if kind == "drive":
        sk = b.get("state_kind")
        st = clean(b.get("state") or "idle", a)
        if b.get("progress") is not None and sk == "job":
            st += f" {int(b.get('progress') or 0)}%"
        segs.append(("  " + st, C_CYAN if sk in ("job", "queued") else ""))
    if b.get("identifying"):
        segs.append((f"  {g['mark']} BLINKING", C_BLINK))
    if b.get("suggested"):
        segs.append(("  ", ""))
        segs.append((" TAKE ", C_TAKE))
    _put_segs(cv, r, c, w, segs, g)


def _compact_bay_detail(b: dict, g: dict, a: bool) -> list | None:
    if b.get("kind") != "drive":
        return None
    count = b.get("night_count")
    oldest, newest = b.get("oldest_night"), b.get("newest_night")
    if oldest and newest and oldest != newest:
        segs = [(f"   {oldest[5:]} to {newest[5:]}", "")]
    else:
        segs = [(f"   newest {newest or g['dash']}", "")]
    if count is not None:
        segs.append((f" ({count})", C_GREY))
    sp = capacity_split(b)
    if sp:
        pct = max(0, min(100, round(100 * sp["used"] / sp["cap"])))
        segs += [("  used ", C_GREY), (f"{pct}%", C_CYAN), (" free ", C_GREY),
                 (fmt_short(sp["usable"]), C_GREEN)]
    segs.append(("  ", ""))
    segs += _smart_segs(b.get("smart"), g, a)
    return segs


def _compact(cv: _Canvas, s: dict, g: dict, a: bool, wrap: bool, log_lines: int | None = None) -> None:
    cols, rows = cv.cols, cv.rows
    avail = rows - 2
    bays = list((s.get("bays") or [])[:BAYS]) + list(s.get("extra") or [])
    main = []
    details = []
    errs = []
    for b in bays:
        main.append(b)
        details.append(_compact_bay_detail(b, g, a))
        errs.append([clean(e, a) for e in (b.get("errors") or [])][:1])
    alerts = _alert_lines(s, cols - 2, False, a)
    n_main = len(main)
    n_det = sum(1 for d in details if d)
    n_err = sum(len(e) for e in errs)
    use_det = n_main + n_det + n_err + min(len(alerts), 3) + 2 <= avail
    use_err = n_main + n_err + min(len(alerts), 1) + 1 <= avail
    r = 1
    end = rows - 1
    for b, det, er in zip(main, details, errs):
        if r >= end:
            break
        _compact_bay_line(cv, r, 0, cols, b, g, a)
        r += 1
        if use_det and det and r < end:
            _put_segs(cv, r, 0, cols, det, g)
            r += 1
        if use_err:
            for e in er:
                if r < end:
                    cv.put(r, 3, _fit(e, cols - 3, g), C_RED)
                    r += 1
    room = end - r
    if room > 0:
        if alerts:
            cap = min(len(alerts), 3, max(1, room // 2))
            for i, segs in enumerate(alerts[:cap]):
                if i == cap - 1 and len(alerts) > cap:
                    cv.put(r, 0, _fit(f"+{len(alerts) - i} alerts — see the web page", cols, g), C_YELLOW)
                else:
                    _put_segs(cv, r, 0, cols, segs, g)
                r += 1
        else:
            cv.put(r, 0, _fit("No alerts.", cols, g), C_GREEN)
            r += 1
    if log_lines is not None:
        end = min(end, r + 1 + log_lines) if log_lines else r
    if end - r >= 2:
        cv.put(r, 0, (g["h"] * 2 + " Log (newest first) " + g["h"] * cols)[:cols], C_GREY)
        r += 1
        for e in s.get("events") or []:
            if r >= end:
                break
            for segs in _event_lines(e, cols, wrap, a):
                if r >= end:
                    break
                _put_segs(cv, r, 0, cols, segs, g)
                r += 1


def layout_for(cols: int, rows: int, log: str = "small") -> str:
    """tiny | compact (one line per bay) | bays (bay boxes first, small log or none) |
    full (2x2 bays beside a big alerts + log column; only with log "big")."""
    if cols < MIN_COLS or rows < MIN_ROWS:
        return "tiny"
    if log == "big" and cols >= COMPACT_COLS and rows >= COMPACT_ROWS:
        return "full"
    if cols >= BAYS_COLS and rows >= BAYS_ROWS:
        return "bays"
    return "compact"


def render(snapshot: dict, cols: int, rows: int, unicode: bool = True, wrap: bool = False,
           paused: bool = False, color: bool = True, log: str = "small") -> list[str]:
    """The screen for a cols x rows terminal: exactly ``rows`` lines, each exactly ``cols``
    visible characters (SGR sequences excluded). ``color=False`` gives plain text."""
    cols = max(1, min(int(cols or 80), MAX_COLS))
    rows = max(1, min(int(rows or 24), MAX_ROWS))
    g = UNI if unicode else ASC
    a = not unicode
    cv = _Canvas(cols, rows)
    s = snapshot or {}
    log = log if log in LOG_MODES else "small"
    kind = layout_for(cols, rows, log)
    if kind == "tiny":
        msgs = ["make the window bigger", f"(at least {MIN_COLS}x{MIN_ROWS})"]
        mid = max(0, rows // 2 - 1)
        for i, m in enumerate(msgs):
            m = m[:cols]
            cv.put(mid + i, max(0, (cols - len(m)) // 2), m, C_YELLOW if i == 0 else C_GREY)
        return cv.lines(color)
    _header(cv, s, g, a, paused, compact=(kind == "compact"))
    if kind == "full":
        _full(cv, s, g, a, wrap)
    elif kind == "bays":
        _bays(cv, s, g, a, 0 if log == "off" else SMALL_LOG_LINES)
    else:
        _compact(cv, s, g, a, wrap, None if log == "big" else (0 if log == "off" else SMALL_LOG_LINES))
    _keybar(cv, s, g, a, paused, wrap, log)
    return cv.lines(color)


def plain_text(snapshot: dict, cols: int = 120, rows: int = 34, unicode: bool = True,
               log: str = "small") -> str:
    """One-shot plain-text snapshot (ssh with a command, or without a terminal)."""
    lines = render(snapshot, cols, rows, unicode=unicode, wrap=True, color=False, log=log)
    return "\n".join(ln.rstrip() for ln in lines) + "\n"
