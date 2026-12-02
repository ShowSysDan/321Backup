"""
Database-backed settings store (same pattern as Leash).

On startup:
  1. seed_defaults() — for each schema key with no DB row, write the value
     from the environment (first boot only, when SEED_FROM_ENV) or the
     schema default.
  2. load_into_app() — every DB row overwrites app.config, so the DB is the
     single source of truth.

update_setting() writes the DB row, updates app.config, and re-applies
anything that depends on the key (scheduler jobs, syslog handler).
"""
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

SETTINGS_SCHEMA: list[dict] = [
    # ── Source ────────────────────────────────────────────────────────────
    dict(key="SOURCE_ROOT", type="path", default="/home/pgbackups", group="Source",
         label="Nightly dump folder",
         description="Where refresh-test-db.sh writes YYYY-MM-DD folders (globals.sql + <db>.dump)."),
    dict(key="REFRESH_LOG", type="path", default="/var/log/pg-refresh.log", group="Source",
         label="Refresh log",
         description="Log of the 02:00 refresh. Used to tell whether a night finished cleanly."),
    dict(key="REQUIRE_REFRESH_DONE", type="bool", default="true", group="Source",
         label="Only copy nights that finished cleanly",
         description="Skip a night unless the refresh log shows '=== refresh done' for it with no ERROR line."),
    dict(key="PG_BIN_DIR", type="path", default="/usr/lib/postgresql/17/bin", group="Source",
         label="PostgreSQL bin directory",
         description="Where pg_restore / psql / createdb live. Falls back to PATH if a tool is missing here."),

    # ── Drives ────────────────────────────────────────────────────────────
    dict(key="DRIVE_BACKEND", type="choice", default="linux", choices=["linux", "sim"], group="Drives",
         label="Drive backend",
         description="linux = real dock drives via lsblk and the privileged helper. sim = folders under the simulated drive root (testing only)."),
    dict(key="SIM_DRIVE_ROOT", type="path", default="/var/lib/321backup/simdrives", group="Drives",
         label="Simulated drive root", description="Only used when the backend is 'sim'."),
    dict(key="MOUNT_ROOT", type="path", default="/mnt/321backup", group="Drives",
         label="Mount root", description="Drives are mounted under here only while a job is using them."),
    dict(key="DRIVE_TRANSPORTS", type="string", default="usb", group="Drives",
         label="Dock transports",
         description="Comma-separated lsblk TRAN values treated as dock drives (the Blackmagic dock shows as usb)."),
    dict(key="DRIVE_EXCLUDE", type="string", default="", group="Drives",
         label="Never touch",
         description="Comma-separated serial numbers or /dev names that 321Backup must ignore."),
    dict(key="DRIVE_POLL_SECONDS", type="int", default="10", min=2, max=300, group="Drives",
         label="Dock poll interval (s)", description="How often the dock is checked for inserted/removed drives."),
    dict(key="INSERT_SETTLE_SECONDS", type="int", default="30", min=0, max=600, group="Drives",
         label="Insert settle delay (s)", description="Wait this long after a drive appears before syncing it."),
    dict(key="RESERVE_PERCENT", type="int", default="10", min=0, max=50, group="Drives",
         label="Free-space reserve (%)",
         description="Always leave this much of each SSD free. The oldest nights are purged to make room."),
    dict(key="FULL_READ_VERIFY", type="bool", default="true", group="Drives",
         label="Full-read verify",
         description="After copying (and when scrubbing), decompress every dump end to end with pg_restore -f /dev/null."),

    # ── Schedule ──────────────────────────────────────────────────────────
    dict(key="DAILY_SYNC_TIME", type="time", default="03:30", group="Schedule",
         label="Daily sync time", description="Local time to copy new nights to every drive in the dock."),
    dict(key="SYNC_ON_INSERT", type="bool", default="true", group="Schedule",
         label="Sync when a drive is inserted", description="Copy anything new as soon as a drive comes back."),
    dict(key="SCRUB_INTERVAL_DAYS", type="int", default="30", min=0, max=365, group="Schedule",
         label="Re-verify interval (days)",
         description="Re-hash and re-read every night on a drive when its last check is older than this. 0 = never automatically."),

    # ── Verify restore ────────────────────────────────────────────────────
    dict(key="VERIFY_ENABLED", type="bool", default="true", group="Verify Restore",
         label="Weekly verify restore", description="Restore the newest SSD copy into local PostgreSQL and compare it to the test copy."),
    dict(key="VERIFY_DAY", type="choice", default="sun", choices=_DAYS, group="Verify Restore",
         label="Day", description="Day of week for the verify restore."),
    dict(key="VERIFY_TIME", type="time", default="23:00", group="Verify Restore",
         label="Time", description="Local time for the verify restore."),
    dict(key="VERIFY_MAX_AGE_HOURS", type="int", default="24", min=1, max=24 * 14, group="Verify Restore",
         label="Maximum backup age (h)", description="Only verify an SSD night at most this old (measured from its 02:00 dump)."),
    dict(key="VERIFY_MODE", type="choice", default="sidebyside", choices=["sidebyside", "replace"], group="Verify Restore",
         label="Restore mode",
         description="sidebyside restores as <db>_321verify next to the test copy and compares. replace drops the test copy and restores over it (the 02:00 refresh rebuilds it)."),
    dict(key="VERIFY_KEEP_DBS", type="bool", default="false", group="Verify Restore",
         label="Keep _321verify databases", description="Leave the side-by-side databases in place after comparing."),
    dict(key="VERIFY_SIZE_TOLERANCE_PCT", type="int", default="10", min=0, max=100, group="Verify Restore",
         label="Size tolerance (%)", description="Allowed difference in database size between the restored copy and the test copy."),
    dict(key="RESTORE_JOBS", type="int", default="2", min=1, max=16, group="Verify Restore",
         label="Parallel restore workers", description="pg_restore -j. headset has 4 GB RAM; keep this small."),
    dict(key="LOCAL_PG_HOST", type="string", default="", group="Verify Restore",
         label="Local PostgreSQL host",
         description="Empty = Unix socket (peer auth). Only a socket directory or localhost is accepted: restores drop and recreate databases."),
    dict(key="LOCAL_PG_PORT", type="int", default="5432", min=1, max=65535, group="Verify Restore",
         label="Local PostgreSQL port", description=""),
    dict(key="LOCAL_PG_USER", type="string", default="backup321", group="Verify Restore",
         label="Local PostgreSQL role", description="Superuser role used for restores (created by install.sh)."),
    dict(key="HOLD_FLAG_PATH", type="path", default="/var/lib/321backup/hold-refresh", group="Verify Restore",
         label="Hold-refresh flag file",
         description="While this file exists the patched 02:00 refresh skips its run (see docs/SCRIPT_PATCH.md)."),

    # ── Syslog ────────────────────────────────────────────────────────────
    dict(key="SYSLOG_ENABLED", type="bool", default="true", group="Syslog",
         label="Enable syslog", description="Send every job step and event to syslog."),
    dict(key="SYSLOG_HOST", type="string", default="10.201.2.102", group="Syslog",
         label="Syslog host", description="Remote syslog server. Empty = local /dev/log."),
    dict(key="SYSLOG_PORT", type="int", default="514", min=1, max=65535, group="Syslog",
         label="Syslog port", description=""),
    dict(key="SYSLOG_PROTOCOL", type="choice", default="udp", choices=["udp", "tcp"], group="Syslog",
         label="Protocol", description=""),
    dict(key="SYSLOG_FACILITY", type="choice", default="local0",
         choices=["local0", "local1", "local2", "local3", "local4", "local5", "local6", "local7", "user", "daemon"],
         group="Syslog", label="Facility", description=""),
    dict(key="SYSLOG_TAG", type="string", default="321backup", group="Syslog",
         label="Tag (app name)", description="Program name / APP-NAME on each message."),
    dict(key="SYSLOG_FORMAT", type="choice", default="rfc5424", choices=["rfc5424", "rfc3164"], group="Syslog",
         label="Message format", description="Use rfc3164 if the server shows garbled lines."),

    # ── Uptime Kuma ───────────────────────────────────────────────────────
    dict(key="KUMA_PUSH_URL", type="url", default="", group="Uptime Kuma", sensitive=True,
         label="Push URL",
         description="Uptime Kuma 'Push' monitor URL, e.g. http://kuma:3001/api/push/AbCdEf. Empty = disabled."),
    dict(key="KUMA_HEARTBEAT_MINUTES", type="int", default="5", min=1, max=1440, group="Uptime Kuma",
         label="Heartbeat interval (min)", description="Set the Kuma monitor's heartbeat interval a bit longer than this."),
    dict(key="KUMA_STALE_HOURS", type="int", default="30", min=1, max=24 * 30, group="Uptime Kuma",
         label="Stale after (h)", description="Report DOWN if no drive has received a fresh night within this many hours."),
]

SCHEMA_MAP: dict[str, dict] = {s["key"]: s for s in SETTINGS_SCHEMA}
_SCHEDULE_KEYS = {"DRIVE_POLL_SECONDS", "DAILY_SYNC_TIME", "VERIFY_ENABLED", "VERIFY_DAY",
                  "VERIFY_TIME", "KUMA_HEARTBEAT_MINUTES"}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ── Coercion / validation ────────────────────────────────────────────────

LOCAL_PG_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def local_pg_host_ok(value: str) -> bool:
    """LOCAL_PG_HOST may only name the local cluster: empty, a socket directory or loopback."""
    v = (value or "").strip()
    return v == "" or (v.startswith("/") and "\x00" not in v and "\n" not in v) or v.lower() in LOCAL_PG_HOSTS

def coerce(key: str, raw: str) -> Any:
    s = SCHEMA_MAP.get(key)
    if not s:
        return raw
    raw = "" if raw is None else str(raw)
    if s["type"] == "int":
        try:
            return int(raw)
        except (ValueError, TypeError):
            return int(s["default"])
    if s["type"] == "bool":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return raw


def validate(key: str, raw: Any) -> tuple[bool, str, str]:
    """Return (ok, cleaned_string, error_message)."""
    s = SCHEMA_MAP.get(key)
    if not s:
        return False, "", f"Unknown setting {key!r}"
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    val = "" if raw is None else str(raw).strip()
    t = s["type"]
    if t == "int":
        try:
            n = int(val)
        except ValueError:
            return False, val, f"{s['label']}: must be a whole number"
        if "min" in s and n < s["min"] or "max" in s and n > s["max"]:
            return False, val, f"{s['label']}: must be between {s.get('min')} and {s.get('max')}"
        return True, str(n), ""
    if t == "bool":
        return True, "true" if val.lower() in ("1", "true", "yes", "on") else "false", ""
    if t == "choice":
        if val not in s["choices"]:
            return False, val, f"{s['label']}: must be one of {', '.join(s['choices'])}"
        return True, val, ""
    if t == "time":
        if not _TIME_RE.match(val):
            return False, val, f"{s['label']}: use 24-hour HH:MM"
        return True, val, ""
    if t == "path":
        if not val.startswith("/") or "\x00" in val or "\n" in val:
            return False, val, f"{s['label']}: must be an absolute path"
        return True, val.rstrip("/") or "/", ""
    if t == "url":
        if val and not re.match(r"^https?://[^\s]+$", val):
            return False, val, f"{s['label']}: must start with http:// or https://"
        return True, val, ""
    if key == "LOCAL_PG_HOST" and not local_pg_host_ok(val):
        return False, val, (f"{s['label']}: must be empty (default socket), a socket directory "
                            "(absolute path) or localhost / 127.0.0.1 / ::1 — restores drop databases, "
                            "so they never go to another server")
    if key == "SYSLOG_TAG" and not re.match(r"^[A-Za-z0-9._-]{1,32}$", val):
        return False, val, f"{s['label']}: letters, digits, . _ - only (max 32)"
    if "\n" in val or "\x00" in val:
        return False, val, f"{s['label']}: invalid characters"
    return True, val, ""


# ── Public API ───────────────────────────────────────────────────────────

def seed_defaults(app) -> None:
    from app import db
    from app.models import AppSetting

    existing = {r.key for r in AppSetting.query.all()}
    inserted = 0
    for s in SETTINGS_SCHEMA:
        if s["key"] in existing:
            continue
        value = s["default"]
        env_val = os.environ.get(s["key"]) if app.config.get("SEED_FROM_ENV") else None
        if env_val is not None:
            ok, cleaned, _ = validate(s["key"], env_val)
            if ok:
                value = cleaned
        db.session.add(AppSetting(
            key=s["key"], value=value, value_type=s["type"], label=s["label"],
            description=s.get("description", "")[:512], group_name=s["group"],
            sensitive=s.get("sensitive", False),
        ))
        inserted += 1
    if inserted:
        db.session.commit()
        logger.info("settings: seeded %d key(s)", inserted)


def load_into_app(app) -> None:
    from app.models import AppSetting

    seed_defaults(app)
    for row in AppSetting.query.all():
        if row.key in SCHEMA_MAP:
            app.config[row.key] = coerce(row.key, row.value)


def update_setting(app, key: str, raw_value: Any, *, apply: bool = True) -> None:
    """Validate, persist, update app.config. Raises ValueError on bad input."""
    from app import db
    from app.models import AppSetting

    ok, cleaned, msg = validate(key, raw_value)
    if not ok:
        raise ValueError(msg)
    row = db.session.get(AppSetting, key)
    s = SCHEMA_MAP[key]
    if row is None:
        row = AppSetting(key=key, value_type=s["type"], label=s["label"],
                         description=s.get("description", "")[:512], group_name=s["group"],
                         sensitive=s.get("sensitive", False))
        db.session.add(row)
    row.value = cleaned
    db.session.commit()
    app.config[key] = coerce(key, cleaned)
    if apply:
        apply_side_effects(app, [key])


def apply_side_effects(app, keys) -> None:
    keys = set(keys)
    if any(k.startswith("SYSLOG_") for k in keys):
        try:
            from app.services.syslog_service import apply_syslog_config
            apply_syslog_config(app)
        except Exception:
            logger.exception("settings: failed to reapply syslog config")
    if keys & _SCHEDULE_KEYS:
        try:
            from app.services.scheduler import reschedule
            reschedule(app)
        except Exception:
            logger.exception("settings: failed to reschedule jobs")
    if "DRIVE_BACKEND" in keys or "SIM_DRIVE_ROOT" in keys:
        try:
            from app.services.drives import reset_backend
            reset_backend()
        except Exception:
            logger.exception("settings: failed to reset drive backend")


def all_settings_dicts(mask_sensitive: bool = True) -> list[dict]:
    from app.models import AppSetting

    rows = {r.key: r.value for r in AppSetting.query.all()}
    out = []
    for s in SETTINGS_SCHEMA:
        value = rows.get(s["key"], s["default"])
        sens = s.get("sensitive", False)
        out.append({
            "key": s["key"],
            "value": "***" if (mask_sensitive and sens and value) else value,
            "type": s["type"],
            "choices": s.get("choices"),
            "group": s["group"],
            "label": s["label"],
            "description": s.get("description", ""),
            "sensitive": sens,
            "min": s.get("min"),
            "max": s.get("max"),
        })
    return out


def grouped_settings(mask_sensitive: bool = True) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for s in all_settings_dicts(mask_sensitive):
        groups.setdefault(s["group"], []).append(s)
    return groups
