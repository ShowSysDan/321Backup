"""
Settings store.

There is no login, so anyone on the LAN can use the settings page. Settings are
therefore split in two:

  * Operational knobs (times, intervals, reserve, verify options, syslog format...)
    live in the app's SQLite database and are edited at /settings.
  * LOCKED settings (``locked=True`` below): paths, programs, the drive backend and
    filters, the local PostgreSQL connection and the SSH readout listener. A change to
    one of them could run a program of an attacker's choice, delete or write files,
    erase a disk or send a restore to another server. They are read from the environment (``.env``
    in the app folder, mode 0600) at start-up, shown read-only on /settings,
    and the web API refuses to change them. A value for a locked key that is still
    in the database (from an older version) is ignored, with a WARNING.

On startup:
  1. seed_defaults() — for each editable key with no DB row, write the value
     from the environment (first boot only, when SEED_FROM_ENV) or the default.
     Keys that were locked before 0.6.0 (MOVED_FROM_ENV: the syslog and Kuma
     destinations) take their .env value once, the first time this version starts.
  2. load_into_app() — editable keys from the DB, locked keys from the
     environment (else the default).

update_setting() is the in-process API (tests, scripts): it accepts every key.
The HTTP layer (app/routes/settings_api.py) refuses locked keys.
"""
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

SETTINGS_SCHEMA: list[dict] = [
    # ── Source ────────────────────────────────────────────────────────────
    dict(key="SOURCE_ROOT", locked=True, type="path", default="/home/pgbackups", group="Source",
         label="Nightly dump folder",
         description="Where refresh-test-db.sh writes YYYY-MM-DD folders (globals.sql + <db>.dump)."),
    dict(key="REFRESH_LOG", locked=True, type="path", default="/var/log/pg-refresh.log", group="Source",
         label="Refresh log",
         description="Log of the 02:00 refresh. Used to tell whether a night finished cleanly."),
    dict(key="REQUIRE_REFRESH_DONE", type="bool", default="true", group="Source",
         label="Only copy nights that finished cleanly",
         description="Skip a night unless the refresh log shows '=== refresh done' for it with no ERROR line."),
    dict(key="PG_BIN_DIR", locked=True, type="path", default="/usr/lib/postgresql/17/bin", group="Source",
         label="PostgreSQL bin directory",
         description="Where pg_restore / psql / createdb live. Falls back to PATH if a tool is missing here."),

    # ── Drives ────────────────────────────────────────────────────────────
    dict(key="DRIVE_BACKEND", locked=True, type="choice", default="linux", choices=["linux", "sim"], group="Drives",
         label="Drive backend",
         description="linux = real dock drives via lsblk and the privileged helper. sim = folders under the simulated drive root (testing only)."),
    dict(key="SIM_DRIVE_ROOT", locked=True, type="path", default="/var/lib/321backup/simdrives", group="Drives",
         label="Simulated drive root", description="Only used when the backend is 'sim'."),
    dict(key="MOUNT_ROOT", locked=True, type="path", default="/mnt/321backup", group="Drives",
         label="Mount root", description="Drives are mounted under here only while a job is using them."),
    dict(key="DRIVE_TRANSPORTS", locked=True, type="string", default="usb", group="Drives",
         label="Dock transports",
         description="Comma-separated lsblk TRAN values treated as dock drives (the Blackmagic dock shows as usb)."),
    dict(key="DRIVE_EXCLUDE", locked=True, type="string", default="", group="Drives",
         label="Never touch",
         description="Comma-separated serial numbers or /dev names that 321Backup must ignore."),
    dict(key="DRIVE_ALLOWED_MODELS", locked=True, type="string", default="", group="Drives",
         label="Dock pin: allowed models",
         description="Comma-separated patterns (* and ? allowed) matched against each disk's vendor and model "
                     "as lsblk reports them, e.g. 'Samsung*T7*'. Empty = any USB disk. Read from "
                     "/etc/321backup/helper.conf when that file sets it (the helper enforces the same pin)."),
    dict(key="DRIVE_ALLOWED_PATHS", locked=True, type="string", default="", group="Drives",
         label="Dock pin: allowed ports",
         description="Comma-separated patterns matched against the disk's /dev/disk/by-path name, e.g. "
                     "'pci-0000:00:14.0-usb-0:2.*'. Empty = any port. Read from /etc/321backup/helper.conf."),
    dict(key="DRIVE_POLL_SECONDS", type="int", default="10", min=2, max=300, group="Drives",
         label="Dock poll interval (s)", description="How often the dock is checked for inserted/removed drives."),
    dict(key="INSERT_SETTLE_SECONDS", type="int", default="30", min=0, max=600, group="Drives",
         label="Insert settle delay (s)", description="Wait this long after a drive appears before syncing it."),
    dict(key="DRIVE_AWAY_WARN_DAYS", type="int", default="14", min=0, max=365, group="Drives",
         label="Warn when a drive is away for (days)",
         description="A drive that has not been in the dock for this many days gets a warning on the Drives "
                     "page and the banner, and one DRIVE_AWAY_LONG event to syslog. 0 = never warn."),
    dict(key="OFFSITE_WARN_DAYS", type="int", default="7", min=0, max=365, group="Drives",
         label="Warn when no fresh copy is off-site for (days)",
         description="With two or more drives: warn (banner and ntfy) when the newest night on any drive "
                     "away from the dock is older than this, or every drive has been in the dock this long, "
                     "i.e. the drives are not being rotated out. 0 = never warn."),
    dict(key="RESERVE_PERCENT", type="int", default="10", min=0, max=50, group="Drives",
         label="Free-space reserve (%)",
         description="Always leave this much of each SSD free. The oldest nights are purged to make room."),
    dict(key="IDENTIFY_SECONDS", type="int", default="30", min=1, max=300, group="Drives",
         label="Identify: blink for (s)",
         description="How long Identify (and 'Which drive do I take?') blinks a bay's light."),
    dict(key="IDENTIFY_ON_MS", type="int", default="500", min=100, max=5000, group="Drives",
         label="Identify: light on (ms)",
         description="Each blink reads the SSD continuously for this long, which keeps its bay light lit. "
                     "The dock holds its light for about 1 s at minimum, so a shorter time still shows "
                     "as a ~1 s flash; it only means less reading. Read-only: nothing is ever written."),
    dict(key="IDENTIFY_OFF_MS", type="int", default="3000", min=100, max=5000, group="Drives",
         label="Identify: light off (ms)",
         description="Pause without any reading between two blinks, so the light goes dark."),
    dict(key="FULL_READ_VERIFY", locked=True, type="bool", default="true", group="Drives",
         label="Full-read verify",
         description="After copying (and when scrubbing), decompress every dump end to end with pg_restore -f /dev/null. "
                     "It is the only check that catches a truncated dump on a drive, so it can only be turned off in "
                     ".env (and a banner shows while it is off). The check of each new night on headset always does it."),

    # ── Drive health (SMART) ──────────────────────────────────────────────
    dict(key="SMART_ENABLED", type="bool", default="true", group="Drive health",
         label="Monitor SSD health (SMART)",
         description="Read each SSD's own health report when it is inserted, after each sync and once a day; "
                     "warn early and estimate how long it will last. Read-only. Off = only the Read SMART "
                     "button works, and no SMART warnings are shown."),
    dict(key="SMART_DAILY_TIME", type="time", default="06:15", group="Drive health",
         label="Daily reading time", description="Local time to read the health of every drive in the dock."),
    dict(key="SMART_TEMP_WARN_C", type="int", default="60", min=30, max=90, group="Drive health",
         label="Temperature warning (°C)", description="Warn when an SSD reports a higher temperature than this."),
    dict(key="SMART_WEAR_WARN_PCT", type="int", default="80", min=1, max=99, group="Drive health",
         label="Wear warning (%)",
         description="Warn when this much of an SSD's rated life is used. At 95 % it is an error: replace the drive."),
    dict(key="SMART_RATED_TBW", type="int", default="0", min=0, max=100000, group="Drive health",
         label="Rated endurance (TB written)",
         description="How many terabytes the SSDs are rated to write (TBW), for the life forecast. "
                     "0 = look it up by model (Samsung 870 EVO 500GB: 300 TB)."),

    # ── Schedule ──────────────────────────────────────────────────────────
    dict(key="DAILY_SYNC_TIME", type="time", default="03:30", group="Schedule",
         label="Daily sync time", description="Local time to copy new nights to every drive in the dock."),
    dict(key="SYNC_ON_INSERT", type="bool", default="true", group="Schedule",
         label="Sync when a drive is inserted", description="Copy anything new as soon as a drive comes back."),
    dict(key="SYNC_RETRY_ENABLED", type="bool", default="true", group="Schedule",
         label="Retry unfinished syncs",
         description="When a sync ends partial or failed (a copy or verify failed, the drive was busy, a "
                     "night changed on headset...), try again automatically with a growing wait, until "
                     "the drive is up to date. Every retry is reported to syslog."),
    dict(key="SYNC_RETRY_MAX", type="int", default="10", min=1, max=100, group="Schedule",
         label="Retries per streak",
         description="Give up (ERROR SYNC_RETRY_GAVE_UP) after this many retries in a row. The next daily "
                     "sync, a re-insert or a manual sync starts a new streak."),
    dict(key="SYNC_RETRY_MINUTES", type="int", default="2", min=1, max=240, group="Schedule",
         label="First retry after (min)",
         description="Wait before the first retry; each further retry waits twice as long, up to 60 minutes."),
    dict(key="ENCRYPT_NEW_DRIVES", type="bool", default="true", group="Encryption",
         label="Encrypt new drives",
         description="Initialize new SSDs as encrypted (LUKS2) drives once a recovery passphrase is set on the "
                     "Keys page. Existing drives are encrypted from their page."),
    dict(key="JOB_STUCK_HOURS", type="int", default="6", min=1, max=72, group="Schedule",
         label="Job stuck after (h)",
         description="Health turns DOWN when one job has been running longer than this (a hung copy or restore)."),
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
    dict(key="LOCAL_PG_HOST", locked=True, type="string", default="", group="Verify Restore",
         label="Local PostgreSQL host",
         description="Empty = Unix socket (peer auth). Only a socket directory or localhost is accepted: restores drop and recreate databases."),
    dict(key="LOCAL_PG_PORT", locked=True, type="int", default="5432", min=1, max=65535, group="Verify Restore",
         label="Local PostgreSQL port", description=""),
    dict(key="LOCAL_PG_USER", locked=True, type="string", default="", group="Verify Restore",
         label="Local PostgreSQL role",
         description="Superuser role used for restores (created by install.sh). Empty = the service user's own name."),
    dict(key="HOLD_FLAG_PATH", locked=True, type="path", default="/var/lib/321backup/hold-refresh", group="Verify Restore",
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

    # ── ntfy (critical alerts only) ───────────────────────────────────────
    dict(key="NTFY_URL", type="url", default="", group="ntfy", sensitive=True,
         label="Topic URL",
         description="ntfy topic for critical alerts, e.g. https://ntfy.sh/321backup-k7Qx9vPz or "
                     "http://ntfy.lan/backups. Empty = off. Only problems that need a person are sent "
                     "(failed or stale backups, write errors, corrupt copies, failing SSDs, drives away "
                     "too long or not rotated off-site...); everything else stays in syslog. On a public "
                     "server the topic name is the password: make it long and random."),
    dict(key="NTFY_TOKEN", type="string", default="", group="ntfy", sensitive=True,
         label="Access token",
         description="Optional, for a protected topic: an ntfy access token (tk_...) or user:password. "
                     "Cleared when the topic URL moves to another server, unless a new one is entered in "
                     "the same save."),
    dict(key="NTFY_PRIORITY", type="choice", default="high", choices=["urgent", "high", "default"],
         group="ntfy", label="Priority",
         description="ntfy priority of problem messages (urgent = long vibration, even in Do Not Disturb "
                     "where allowed). 'Resolved' messages are always low."),
    dict(key="NTFY_REPEAT_HOURS", type="int", default="24", min=0, max=168, group="ntfy",
         label="Remind every (h)",
         description="Send a problem that is still open again after this many hours. 0 = only once."),
    dict(key="NTFY_SEND_RESOLVED", type="bool", default="true", group="ntfy",
         label="Send 'resolved' messages", description="Say so when a problem that was sent is gone."),

    # ── Status readout over SSH ───────────────────────────────────────────
    dict(key="TERMINAL_SSH_PORT", locked=True, type="int", default="5322", min=0, max=65535, group="Status readout",
         label="SSH port",
         description="Read-only status board for any terminal: ssh -p 5322 status@<this host>. No password, "
                     "like the web page. 0 = off. Changed in .env, then restart 321backup."),
    dict(key="TERMINAL_BIND", locked=True, type="string", default="0.0.0.0", group="Status readout",
         label="Listen address",
         description="IP address the SSH status readout listens on: 0.0.0.0 = every IPv4 address, :: = IPv4 "
                     "and IPv6, or one address of this machine to keep it on one network."),
    dict(key="TERMINAL_MAX_SESSIONS", locked=True, type="int", default="8", min=1, max=64, group="Status readout",
         label="Most viewers at once", description="Further connections get a one-line 'too many viewers' message."),
    dict(key="TERMINAL_REFRESH_SECONDS", type="int", default="2", min=1, max=60, group="Status readout",
         label="Refresh every (s)", description="How often the SSH status readout is updated while someone watches it."),
    dict(key="TERMINAL_LOG", type="choice", default="small", choices=["small", "off", "big"],
         group="Status readout", label="Log on the readout",
         description="small: the four bay boxes fill the screen, with the alerts and the newest 3 log lines "
                     "underneath (best for a wall screen). off: bays and alerts only. big: the bays as 2x2 "
                     "beside a large alerts and log column (needs 110x30). Each viewer can switch with the l key."),
    dict(key="TERMINAL_ASCII", type="bool", default="false", group="Status readout",
         label="Plain ASCII boxes",
         description="Draw the SSH status readout with + - | instead of line-drawing characters for every viewer. "
                     "A single viewer can get this by connecting as ascii@ (ssh -p 5322 ascii@<this host>)."),

    # ── Uptime Kuma ───────────────────────────────────────────────────────
    dict(key="KUMA_PUSH_URL", type="url", default="", group="Uptime Kuma", sensitive=True,
         label="Push URL",
         description="Uptime Kuma 'Push' monitor URL, e.g. http://kuma:3001/api/push/AbCdEf. Empty = disabled."),
    dict(key="KUMA_HEARTBEAT_MINUTES", type="int", default="5", min=1, max=1440, group="Uptime Kuma",
         label="Heartbeat interval (min)", description="Set the Kuma monitor's own heartbeat interval to about twice this, never the same value: with equal values one late push shows as DOWN."),
    dict(key="KUMA_STALE_HOURS", type="int", default="30", min=1, max=24 * 30, group="Uptime Kuma",
         label="Stale after (h)", description="Report DOWN if no drive has received a fresh night within this many hours."),
]

SCHEMA_MAP: dict[str, dict] = {s["key"]: s for s in SETTINGS_SCHEMA}
LOCKED_KEYS = frozenset(s["key"] for s in SETTINGS_SCHEMA if s.get("locked"))
# Alert destinations: read from .env (locked) before 0.6.0, edited on /settings since.
# Changing one is logged to the OLD destination first (settings_api), and pointing Kuma
# elsewhere is seen by Kuma itself (the monitor goes DOWN when pushes stop).
MOVED_FROM_ENV = ("SYSLOG_HOST", "SYSLOG_PORT", "KUMA_PUSH_URL")
# Every alert destination: a change is logged to the old destinations first (settings_api).
ALERT_DESTINATION_KEYS = MOVED_FROM_ENV + ("NTFY_URL",)
_MOVED_MARKER = "_MOVED_FROM_ENV_0_6"     # AppSetting row: the one-time carry-over ran
def _env_file_hint() -> str:
    try:
        from config import BASE_DIR
        return str(BASE_DIR / ".env")
    except Exception:
        return ".env in the app folder"


ENV_FILE_HINT = _env_file_hint()
# Settings whose value is a list of names/patterns: a '#' there is a comment that
# systemd's EnvironmentFile= did not strip (it keeps inline comments), never a value.
_LIST_KEYS = {"DRIVE_EXCLUDE", "DRIVE_TRANSPORTS", "DRIVE_ALLOWED_MODELS", "DRIVE_ALLOWED_PATHS"}
HELPER_CONF_DEFAULT = "/etc/321backup/helper.conf"
# Pin keys the privileged helper also reads from helper.conf.
PIN_KEYS = ("DRIVE_ALLOWED_MODELS", "DRIVE_ALLOWED_PATHS")


def is_locked(key: str) -> bool:
    return key in LOCKED_KEYS
_SCHEDULE_KEYS = {"DRIVE_POLL_SECONDS", "DAILY_SYNC_TIME", "VERIFY_ENABLED", "VERIFY_DAY",
                  "VERIFY_TIME", "KUMA_HEARTBEAT_MINUTES", "SMART_ENABLED", "SMART_DAILY_TIME"}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ── Coercion / validation ────────────────────────────────────────────────

LOCAL_PG_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def local_pg_host_ok(value: str) -> bool:
    """LOCAL_PG_HOST may only name the local cluster: empty, a socket directory or loopback."""
    v = (value or "").strip()
    return v == "" or (v.startswith("/") and "\x00" not in v and "\n" not in v) or v.lower() in LOCAL_PG_HOSTS

def urllib_path_ok(url: str) -> bool:
    """An ntfy topic URL has a path (the topic) after the server."""
    from urllib.parse import urlsplit
    try:
        return bool(urlsplit(url).hostname) and bool(urlsplit(url).path.strip("/"))
    except ValueError:
        return False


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
    if t in ("path", "url") or key in _LIST_KEYS or key == "LOCAL_PG_HOST":
        if "#" in val or (t == "path" and re.search(r"\s", val)):
            return False, val, (f"{s['label']}: contains '#' or spaces ({val[:60]!r}). In .env, put comments on "
                                "their own line: systemd keeps everything after the '=' as the value")
    if t == "path":
        if not val.startswith("/") or "\x00" in val or "\n" in val:
            return False, val, f"{s['label']}: must be an absolute path"
        return True, val.rstrip("/") or "/", ""
    if t == "url":
        if val and not re.match(r"^https?://[^\s]+$", val):
            return False, val, f"{s['label']}: must start with http:// or https://"
        if key == "NTFY_URL" and val and not urllib_path_ok(val):
            return False, val, f"{s['label']}: must include the topic, e.g. https://ntfy.sh/my-topic"
        return True, val, ""
    if key == "LOCAL_PG_HOST" and not local_pg_host_ok(val):
        return False, val, (f"{s['label']}: must be empty (default socket), a socket directory "
                            "(absolute path) or localhost / 127.0.0.1 / ::1 — restores drop databases, "
                            "so they never go to another server")
    if key == "DRIVE_TRANSPORTS":
        parts = [p.strip().lower() for p in val.split(",") if p.strip()]
        if not parts or any(p != "usb" for p in parts):
            return False, val, (f"{s['label']}: only 'usb' is supported (the privileged helper refuses "
                                "anything that is not a USB disk)")
        return True, ",".join(parts), ""
    if key in PIN_KEYS and not re.match(r"^[A-Za-z0-9 _.:*?,/+\-\[\]]*$", val):
        return False, val, f"{s['label']}: letters, digits, spaces and . _ - : * ? , / + [ ] only"
    if key == "TERMINAL_BIND":
        import ipaddress
        try:
            ipaddress.ip_address(val)
        except ValueError:
            return False, val, f"{s['label']}: must be an IP address, e.g. 0.0.0.0, :: or 10.201.2.20"
        return True, val, ""
    if key == "SYSLOG_TAG" and not re.match(r"^[A-Za-z0-9._-]{1,32}$", val):
        return False, val, f"{s['label']}: letters, digits, . _ - only (max 32)"
    if "\n" in val or "\x00" in val:
        return False, val, f"{s['label']}: invalid characters"
    return True, val, ""


# ── Public API ───────────────────────────────────────────────────────────

def seed_defaults(app) -> None:
    from app import db
    from app.models import AppSetting

    rows = {r.key: r for r in AppSetting.query.all()}
    existing = set(rows)
    inserted = 0
    if _MOVED_MARKER not in existing:
        # Upgrade to 0.6.0: the .env value of a formerly locked key wins over any stale
        # row an even older version left in the database, once.
        for key in MOVED_FROM_ENV:
            if not app.config.get("SEED_FROM_ENV"):
                continue
            env_val = os.environ.get(key)
            if env_val is None:
                if key in rows:     # left by a version before these were locked: was ignored
                    rows[key].value = SCHEMA_MAP[key]["default"]
                continue
            ok, cleaned, msg = validate(key, env_val)
            if not ok:
                logger.error("settings: %s in .env is invalid (%s); not carried over", key, msg)
                continue
            s = SCHEMA_MAP[key]
            row = rows.get(key)
            if row is None:
                row = AppSetting(key=key, value_type=s["type"], label=s["label"],
                                 description=s.get("description", "")[:512], group_name=s["group"],
                                 sensitive=s.get("sensitive", False))
                db.session.add(row)
                existing.add(key)
            row.value = cleaned
            logger.info("settings: %s carried over from .env; it is edited on the Settings page from now on", key)
        db.session.add(AppSetting(key=_MOVED_MARKER, value="1", value_type="string", label=_MOVED_MARKER,
                                  description="", group_name="internal", sensitive=False))
        inserted += 1
    for s in SETTINGS_SCHEMA:
        if s["key"] in existing or s.get("locked"):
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


def read_helper_conf(path: str | None = None) -> dict[str, str]:
    """KEY=VALUE pairs from the root-owned helper.conf (the dock pin). Never executed,
    only parsed; unknown keys and malformed lines are ignored. {} if unreadable."""
    out: dict[str, str] = {}
    try:
        with open(path or HELPER_CONF_DEFAULT, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k in PIN_KEYS or k == "DRIVE_ALLOWED_USB_IDS":
                    out[k] = v
    except OSError:
        pass
    return out


def _locked_value(app, key: str) -> str:
    """Value of a locked key: helper.conf (pin keys), else the environment, else
    whatever the config class preset, else the default. Invalid values fall back to
    the default with an error in the log."""
    s = SCHEMA_MAP[key]
    raw = None
    if key in PIN_KEYS:
        raw = read_helper_conf(app.config.get("HELPER_CONF")).get(key)
    if raw is None:
        raw = os.environ.get(key)
    if raw is None:
        return s["default"]
    ok, cleaned, msg = validate(key, raw)
    if not ok:
        logger.error("settings: %s from the environment is invalid (%s); using the default", key, msg)
        bad = app.config.setdefault("INVALID_ENV_SETTINGS", [])
        if key not in bad:
            bad.append(key)
        return s["default"]
    return cleaned


def load_into_app(app) -> None:
    from app.models import AppSetting

    seed_defaults(app)
    stale: list[str] = []
    for row in AppSetting.query.all():
        if row.key not in SCHEMA_MAP:
            continue
        if row.key in LOCKED_KEYS:
            if (row.value or "") != (SCHEMA_MAP[row.key]["default"] or "") and row.key not in os.environ:
                stale.append(row.key)
            continue
        app.config[row.key] = coerce(row.key, row.value)
        if row.key in MOVED_FROM_ENV and row.key in os.environ:
            ok, cleaned, _ = validate(row.key, os.environ[row.key])
            if not ok or cleaned != (row.value or ""):
                logger.info("settings: %s in .env is ignored (it is set on the Settings page now); "
                            "delete that line from %s to avoid confusion", row.key, ENV_FILE_HINT)
    app.config["INVALID_ENV_SETTINGS"] = []
    for key in LOCKED_KEYS:
        app.config[key] = coerce(key, _locked_value(app, key))
    _enforce_backend_policy(app)
    if stale:
        msg = (f"setting(s) {', '.join(sorted(stale))} are stored in the database by an older version "
               f"and are now IGNORED: they can only be set in {ENV_FILE_HINT} (then restart 321backup)")
        logger.warning(msg)
        app.config["STALE_LOCKED_SETTINGS"] = sorted(stale)
        try:
            from app.services.events import event
            event("WARNING", "SETTINGS_MOVED_TO_ENV", msg)
        except Exception:
            pass


def _enforce_backend_policy(app) -> None:
    """The simulated backend turns every sub-folder of SIM_DRIVE_ROOT into an erasable
    'drive' and hides the real dock. In production it needs ALLOW_SIM_BACKEND=1."""
    if (app.config.get("DRIVE_BACKEND") or "linux") != "sim":
        return
    if app.config.get("PRODUCTION") and not app.config.get("ALLOW_SIM_BACKEND"):
        logger.error("settings: DRIVE_BACKEND=sim is refused in production (set ALLOW_SIM_BACKEND=1 "
                     "in .env only on a test machine); using the real dock (linux)")
        app.config["DRIVE_BACKEND"] = "linux"


def update_setting(app, key: str, raw_value: Any, *, apply: bool = True) -> None:
    """Validate, persist, update app.config. Raises ValueError on bad input."""
    from app import db
    from app.models import AppSetting

    ok, cleaned, msg = validate(key, raw_value)
    if not ok:
        raise ValueError(msg)
    if key in LOCKED_KEYS:
        # Locked keys never live in the database (see the module docstring): this
        # in-process call only changes the running configuration.
        app.config[key] = coerce(key, cleaned)
        if apply:
            apply_side_effects(app, [key])
        return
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
    if keys & {"DRIVE_BACKEND", "SIM_DRIVE_ROOT", "MOUNT_ROOT", "DRIVE_TRANSPORTS", "DRIVE_EXCLUDE",
               "DRIVE_ALLOWED_MODELS", "DRIVE_ALLOWED_PATHS"}:
        try:
            from app.services.drives import reset_backend
            reset_backend()
        except Exception:
            logger.exception("settings: failed to reset drive backend")


def all_settings_dicts(mask_sensitive: bool = True) -> list[dict]:
    from app.models import AppSetting

    from flask import current_app, has_app_context

    rows = {r.key: r.value for r in AppSetting.query.all()}
    cfg = current_app.config if has_app_context() else {}
    out = []
    for s in SETTINGS_SCHEMA:
        if s.get("locked"):
            v = cfg.get(s["key"], s["default"])
            value = ("true" if v else "false") if isinstance(v, bool) else str("" if v is None else v)
        else:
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
            "locked": bool(s.get("locked")),
            "source": (("helper.conf / .env" if s["key"] in PIN_KEYS else ".env")
                       if s.get("locked") else "database"),
        })
    return out


def grouped_settings(mask_sensitive: bool = True) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for s in all_settings_dicts(mask_sensitive):
        groups.setdefault(s["group"], []).append(s)
    return groups
