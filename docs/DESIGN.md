# 321Backup — Design & Module Contract

321Backup is a Flask/Python web app that runs on **headset** (10.201.2.103). It
takes the nightly dump folders written by `refresh-test-db.sh` (02:00) under
`/home/pgbackups/YYYY-MM-DD/` and copies them onto grab-and-go SSDs in a
Blackmagic 4-bay dock, proves every copy is intact and readable, keeps each SSD
filled with as many nights as fit (oldest purged first, 10% reserve), reports
progress to syslog and Uptime Kuma, and can restore any night into headset's
local PostgreSQL for weekly verification or recovery.

No login (for now). Same look and structure as Leash (Bootstrap 5 dark,
vendored assets, operational settings stored in DB and edited at /settings, syslog
test button, app factory, APScheduler, gunicorn `--workers 1`). Because there is no
login, settings that pick programs, folders or disks are
read-only in the UI (alert destinations are editable since 0.6.0, with every change
logged to the old destination first) and come from the root-owned `.env` (§3), and the privileged
helper enforces the disk rules itself (§5.6, §8).

---

## 1. Decisions

| Topic | Decision |
|---|---|
| App DB | **SQLite** at `DATABASE_URL` (default `data/321backup.db` in the app folder). Never the Postgres being backed up. `db.create_all()` + additive column helper (no Alembic). |
| What is backed up | The whole night folder from the 02:00 job: `globals.sql`, `<db>.dump` (pg_dump -Fc), any other files. Nothing is re-dumped. |
| When | Daily at **03:30** (setting) to every 321Backup drive in the dock; and **on insert** (after a settle delay) for that drive. |
| Which nights | Every *complete & valid* night on headset that the drive does not already have, **newest first**. If nothing is new → skipped (logged, no error). |
| Space | Keep ≥ **10%** of filesystem size free (setting). To fit a night, delete the drive's **oldest** nights, but never delete a night that is newer than the one being copied. Stop when it cannot fit. |
| Drives | ext4, label `321B-<NAME>`, marker file `/.321backup/drive.json` (format 2: uuid, name, install_id, fs_uuid). Kept **unmounted except while a job is using them**, so they are always safe to pull when no job is running. UI shows “Safe to remove”. Never auto-format; initializing a drive is a manual UI action with typed confirmation. Only a registered drive whose filesystem UUID (and serial) and marker uuid both match is used automatically; every other device is only listed (§8.1). |
| Integrity | SHA-256 per file in `SHA256SUMS` (sha256sum format) + `manifest.json` per night on the drive. After copy: fsync → unmount → remount (drops page cache) → re-hash → `pg_restore -l` → optional full read `pg_restore -f /dev/null`. Only then `.partial` → final name. |
| Scrub | Re-verify every night on a present drive when it was last verified > `SCRUB_INTERVAL_DAYS` (default 30) ago; runs after the sync on insert / daily. |
| Weekly verify restore | Default Sunday **23:00**. Picks the newest night on any present drive, must be ≤ `VERIFY_MAX_AGE_HOURS` (24) old. Restores each db into local PG as `<db>_321verify` (side by side; the live test copy is untouched), compares against the live test copy (`<db>`): exact per-table row counts, table/schema/object counts, db size within tolerance; flags tables present in the dump's TOC but missing/empty after restore. Then drops the `_321verify` dbs (setting to keep). Setting `VERIFY_MODE=replace` instead restores over the test copy (the 02:00 job replaces it anyway). |
| Recovery restore | UI action. Source: a night on headset or a present drive. Target: local PG only, either **suffix** (`<db>_r<YYYYMMDD>`, or `_2`, `_3`… when that exists; never drops anything) or **replace** (typed confirmation; the live db is renamed aside and dropped only after `pg_restore` succeeded, put back on any failure). An invalid headset night or an unverifiable drive copy needs a second typed confirmation. Optional globals. Optional **hold flag** that pauses the 02:00 refresh (requires the one-line script patch in docs/SCRIPT_PATCH.md). The app never touches the production cluster; pushing back to production is a documented manual step. |
| Syslog | Settings in UI: enabled, protocol (udp/tcp), facility, tag (`321backup`), format (rfc3164/rfc5424); host and port in `.env`. Test button. Every job log line goes to syslog, through a bounded queue and one sender thread (a dead server never blocks a caller). |
| Drive health | SMART read through the dock (`smartctl -x -j -d sat`, helper verb `smart`, read-only) on insert, after each sync, daily at `SMART_DAILY_TIME` and on demand; never while a job runs on the drive or it is mounted, and automatic reads also wait while any other drive in the dock has a job (the USB bridge, not SATA, is the risk; the bays may share one). Snapshots in `drive_health`, verdict ok/warn/fail on the Drive row; errors → banner + Kuma DOWN, overall FAILED → excluded from take-suggestion. Linear forecast of wear % and bytes written against rated TBW (§5.14). |
| Uptime Kuma | Push URL setting. Each job end pushes `status=up|down&msg=..`. A heartbeat every `KUMA_HEARTBEAT_MINUTES` pushes overall health (down if last daily sync failed, a source night is missing/invalid, last verify failed, or no drive got a fresh night within `KUMA_STALE_HOURS`). |
| Privileges | The service runs as the user who ran `sudo ./install.sh` (or `--user NAME`), from its git checkout. Probe/mount/umount/fsck/mkfs/chown via **`/usr/local/sbin/321backup-helper`** run with sudo (sudoers allows only that binary), strict argument validation, USB disks on the pinned dock only (`/etc/321backup/helper.conf`). Local PG access as the role named after that user (superuser) over the Unix socket (peer auth). |
| Status readout | Read-only full-screen status board over SSH (0.3.0, §5.15): an embedded asyncssh server on `TERMINAL_SSH_PORT` (5322) in ONE daemon thread with its own event loop, no authentication (like the web UI), only interactive shells with a PTY get the live view; exec/no-PTY → one plain-text snapshot; sftp/scp/forwarding refused. One shared snapshot per refresh, built in an executor with an app context; per-session line diffs. |
| Dev/test | `DRIVE_BACKEND=sim`: drives are directories under `SIM_DRIVE_ROOT/<name>/` (each with `size_bytes` file for simulated capacity). Everything else runs unchanged. |

---

## 2. Layout

```
321Backup/
├── run.py                      # load .env, create_app
├── config.py                   # Config / DevelopmentConfig / ProductionConfig / TestConfig
├── requirements.txt
├── .env.example
├── install.sh                  # creates user, dirs, sudoers, helper, systemd unit
├── deploy/
│   ├── 321backup.service
│   ├── 321backup-helper        # privileged helper (bash, root-owned 0755): probe, mount, umount,
│   │                           # fsck, init, identify, smart, smart-test
│   └── sudoers.321backup
├── docs/DESIGN.md, docs/SCRIPT_PATCH.md, docs/OPERATIONS.md
├── tests/                      # pytest; sim drives; real PG16 where available
└── app/
    ├── __init__.py             # create_app: db, settings, syslog, routes, scheduler, job runner
    ├── __version__.py          # "0.7.1"
    ├── models.py
    ├── routes/
    │   ├── _helpers.py         # err(), json helpers
    │   ├── main.py             # HTML pages
    │   ├── api.py              # /api/* JSON (drives, nights, jobs, actions)
    │   ├── explore_api.py      # /api/explore/* TOC, CSV export
    │   └── settings_api.py     # /api/settings, /api/settings/syslog/test, /api/settings/kuma/test, /api/settings/ntfy/test
    ├── services/
    │   ├── settings_service.py # SETTINGS_SCHEMA, load_into_app, update_setting, all_settings_dicts
    │   ├── syslog_service.py   # apply_syslog_config(app), send_test_message(app)
    │   ├── events.py           # event(level, code, **fields) → logger "321backup.events" + persisted
    │   ├── jobs.py             # JobRunner (single worker thread), JobContext, submit(), cancel
    │   ├── kuma.py             # push(app, status, msg), heartbeat(app)
    │   ├── ntfy.py             # critical alerts to an ntfy topic: check(app), send(), test_send()
    │   ├── pgtools.py          # binaries, pg_restore -l parse, full-read, CSV export, psql helpers
    │   ├── integrity.py        # sha256 file/dir, SHA256SUMS read/write, verify_dir
    │   ├── source.py           # scan /home/pgbackups, refresh-log parsing, SourceNight catalog
    │   ├── drives/
    │   │   ├── __init__.py     # get_backend(app) → DriveBackend
    │   │   ├── base.py         # DriveBackend ABC + DeviceInfo dataclass
    │   │   ├── linux.py        # lsblk + sudo helper
    │   │   ├── sim.py          # directory-backed
    │   │   └── smart_fixtures/ # smartctl -x -j fixtures (sim backend + tests)
    │   ├── drive_manager.py    # poll(), insert detection, mount context manager, initialize
    │   ├── sync.py             # plan + execute copy/prune/verify for one drive
    │   ├── scrub.py            # re-verify nights on a drive
    │   ├── restore.py          # restore night → local PG (verify / suffix / replace), compare
    │   ├── identify.py, take.py  # bay blink, "Which drive do I take?"
    │   ├── health.py           # SMART: parse, analyse, store, forecast, schedule
    │   ├── terminal.py         # SSH status readout: asyncssh server thread, sessions, events
    │   ├── terminal_view.py    # its snapshot builder + pure render(snapshot, cols, rows, ...)
    │   └── scheduler.py        # APScheduler jobs
    ├── templates/              # base, index (dashboard), drives, drive_detail, nights,
    │                           # night_detail (explorer), jobs, job_detail, restore,
    │                           # verify (history), settings
    └── static/css/style.css, static/js/main.js (+ per-page js), static/vendor/*
```

---

## 3. Settings (`SETTINGS_SCHEMA`, groups in UI order)

Each: `key, type (string|int|bool|choice), default, group, label, description, [choices], [sensitive], [locked]`.

**Locked** keys (`locked=True`, `settings_service.LOCKED_KEYS`) are read from the
environment (`.env` in the app folder, via systemd `EnvironmentFile=`) at start-up, never from the DB, shown read-only
on /settings, and refused by `PUT /api/settings` (400, WARNING event
`SETTINGS_REFUSED` with the client address). They are: `SOURCE_ROOT`, `REFRESH_LOG`,
`PG_BIN_DIR`, `DRIVE_BACKEND`, `SIM_DRIVE_ROOT`, `MOUNT_ROOT`, `DRIVE_TRANSPORTS`,
`DRIVE_EXCLUDE`, `DRIVE_ALLOWED_MODELS`, `DRIVE_ALLOWED_PATHS` (these two from
`/etc/321backup/helper.conf` when it sets them), `LOCAL_PG_HOST`, `LOCAL_PG_PORT`,
`LOCAL_PG_USER`, `HOLD_FLAG_PATH`,
`FULL_READ_VERIFY` (alert while off), `TERMINAL_SSH_PORT`, `TERMINAL_BIND`,
`TERMINAL_MAX_SESSIONS`. Path, URL and list values containing `#` (an inline
comment systemd kept) or spaces are refused, the default is used and listed in
`INVALID_ENV_SETTINGS` (banner). A
value for one of them still in the DB is ignored (WARNING `SETTINGS_MOVED_TO_ENV`,
dashboard banner). Extra rules: `DRIVE_TRANSPORTS` may only be `usb`; the linux
backend always uses `/mnt/321backup`; `DRIVE_BACKEND=sim` is refused in production
unless `ALLOW_SIM_BACKEND=1`; `pgtools.bin` refuses a program whose file or folder is
writable by others or not owned by root (or the service user). Every accepted change
is logged with the client address.

**Source** — `SOURCE_ROOT`=`/home/pgbackups`; `REFRESH_LOG`=`/var/log/pg-refresh.log`;
`REQUIRE_REFRESH_DONE` bool true (night must have a `=== refresh done` after its start in the log and no `ERROR:` between);
`PG_BIN_DIR`=`/usr/lib/postgresql/17/bin`.

**Drives** — `DRIVE_BACKEND` choice linux|sim (default linux; sim in dev);
`SIM_DRIVE_ROOT`=`/var/lib/321backup/simdrives`;
`MOUNT_ROOT`=`/mnt/321backup`;
`DRIVE_TRANSPORTS`=`usb` (comma list of lsblk TRAN values considered dock drives);
`DRIVE_EXCLUDE`=`` (comma list of serials or /dev names never touched);
`DRIVE_ALLOWED_MODELS`=`` / `DRIVE_ALLOWED_PATHS`=`` (dock pin; empty = any USB disk);
`DRIVE_POLL_SECONDS`=10; `INSERT_SETTLE_SECONDS`=30;
`RESERVE_PERCENT`=10; `IDENTIFY_SECONDS`=30 (1..300); `IDENTIFY_ON_MS`=500 and `IDENTIFY_OFF_MS`=3000
(100..5000) (§5.13); `FULL_READ_VERIFY` bool true [.env] (copies and scrubs; the source check always full-reads).

**Schedule** — `DAILY_SYNC_TIME`=`03:30`; `SYNC_ON_INSERT` bool true; `JOB_STUCK_HOURS`=6;
`SCRUB_INTERVAL_DAYS`=30.

**Drive health** — `SMART_ENABLED` bool true; `SMART_DAILY_TIME`=`06:15`; `SMART_TEMP_WARN_C`=60
(30–90); `SMART_WEAR_WARN_PCT`=80 (1–99; ≥ 95 % is always an error); `SMART_RATED_TBW`=0 (TB; 0 =
`health.RATED_TBW_TB` by model). Not locked: nothing in them can run a program or touch a disk.

**Verify Restore** — `VERIFY_ENABLED` bool true; `VERIFY_DAY` choice mon..sun default `sun`;
`VERIFY_TIME`=`23:00`; `VERIFY_MAX_AGE_HOURS`=24; `VERIFY_MODE` choice sidebyside|replace;
`VERIFY_KEEP_DBS` bool false; `VERIFY_SIZE_TOLERANCE_PCT`=10; `RESTORE_JOBS`=2;
`LOCAL_PG_HOST`=`` (empty = Unix socket); `LOCAL_PG_PORT`=5432; `LOCAL_PG_USER`=`` (empty = service user's name);
`HOLD_FLAG_PATH`=`/var/lib/321backup/hold-refresh`.

**Syslog** — `SYSLOG_ENABLED` bool true; `SYSLOG_HOST`=`10.201.2.102`; `SYSLOG_PORT`=514;
`SYSLOG_PROTOCOL` choice udp|tcp; `SYSLOG_FACILITY`=`local0`; `SYSLOG_TAG`=`321backup`;
`SYSLOG_FORMAT` choice rfc3164|rfc5424 (default rfc5424).

**Uptime Kuma** — `KUMA_PUSH_URL` string sensitive (e.g. `http://kuma:3001/api/push/abc123`);
`KUMA_HEARTBEAT_MINUTES`=5; `KUMA_STALE_HOURS`=30.

**ntfy** — `NTFY_URL` url sensitive (topic URL, e.g. `https://ntfy.sh/321backup-k7Qx9vPz`, empty = off);
`NTFY_TOKEN` string sensitive (access token `tk_…` or `user:password`; cleared by the settings API when
`NTFY_URL` moves to another server without a new token); `NTFY_PRIORITY` choice urgent|high|default
(high); `NTFY_REPEAT_HOURS`=24 (0..168, 0 = once); `NTFY_SEND_RESOLVED` bool true.
`OFFSITE_WARN_DAYS`=7 (Drives, 0..365, 0 = off).

**Status readout** — `TERMINAL_SSH_PORT` int 5322 (0..65535, 0 = off) [.env]; `TERMINAL_BIND`
IP address `0.0.0.0` [.env] (development without it: 127.0.0.1); `TERMINAL_MAX_SESSIONS`=8 (1..64)
[.env]; `TERMINAL_REFRESH_SECONDS`=2 (1..60); `TERMINAL_ASCII` bool false. Process setting
`TERMINAL_HOST_KEY` (config.py, default `data/ssh_host_key`).

Validation in settings_api: int types parse; `*_TIME` match HH:MM; choice in choices;
`KUMA_PUSH_URL` empty or http(s) URL; `RESERVE_PERCENT` 0..50; paths absolute.
Changing schedule keys reschedules APScheduler jobs; changing SYSLOG_* reapplies syslog.

---

## 4. Data model (SQLAlchemy, SQLite)

All timestamps are naive **UTC** (`datetime.utcnow()`); UI renders local time via JS.

```python
AppSetting(key PK str64, value text, value_type, label, description, group_name, sensitive bool, updated_at)

Drive(id PK, uuid str36 unique   # from /.321backup/drive.json, generated at initialize
      name str64 unique,         # human name, e.g. "Blue-1"
      fs_uuid str64, serial str128, model str128, capacity_bytes bigint,
      first_seen, last_seen, present bool, device_path str64 nullable,
      bay str32 nullable,        # best-effort from by-path
      last_sync_at, last_sync_status str16 (ok|failed|skipped|partial),
      last_scrub_at, used_bytes bigint, free_bytes bigint, notes text,
      prune_hold text nullable,  # set after a failed copy: automatic syncs stop pruning (5.8)
      dirty_since,               # set at mount, cleared by a clean unmount (e2fsck -p before the next mount)
      unsafe_removal_at, unsafe_removal_detail,   # left the dock while not safe to remove (§8.2)
      repair_nights text(json),  # {night: "write"|"delete"} a job was touching (old form: list = write);
                                 # the repair job re-verifies written ones and finishes deleting the others
      fsck_problem text, last_fsck_at,            # e2fsck -p left errors: drive not used until fixed
      inserted_at,               # last absent→present transition (poll) or initialize; take.py rotates by it
      smart_checked_at, smart_verdict str8 (ok|warn|fail|unknown), smart_passed bool,
      smart_wear_pct int, smart_temp_c int, smart_summary text,   # newest SMART reading (5.14)
      smart_error text, smart_error_at, smart_selftest_at)

DriveHealth(id PK, drive_id FK cascade, serial str128 (normalized; the SSD that answered), taken_at, trigger str16 (insert|after_sync|daily|manual),
            verdict str8, passed bool, power_on_hours, power_cycles, wear_pct_used, tbw_bytes (host bytes
            written), temp_c, temp_max_c, reallocated, pending, uncorrectable, crc_errors, unsafe_shutdowns,
            program_fail, erase_fail, runtime_bad_block, used_reserved,   # NULL = not reported
            problems text(json analyze()), raw blob (zlib trimmed smartctl JSON, ~1 KB; NULL after 30 days
            except each drive's newest))   # index (drive_id, taken_at); thinned by health.trim_snapshots()

AppState(key PK, value, updated_at)   # install_id (fallback), last_daily_sync_at

DriveNight(id PK, drive_id FK, night date, size_bytes bigint, file_count int,
           copied_at, verified_at, status str16 (ok|corrupt|missing|partial),
           manifest_sha256 str64, detail text,          # unique(drive_id, night)
           origin str16 (copied|adopted|NULL=before 0.2.1))   # set only by _finalize/_adopt_night;
                                                         # restore trust is decided from it (5.10)

SourceNight(id PK, night date unique, path str512, size_bytes bigint, file_count int,
            databases text (json list), log_status str16 (done|failed|running|unknown),
            valid bool, checked_at, sums_origin str16 (script|app),  # who wrote SHA256SUMS
            dir_mtime float, detail text)

Job(id PK, kind str32 (sync|scrub|verify_restore|restore|initialize|source_check|eject|repair|fsck),
    drive_id FK nullable, night date nullable, params text(json),
    trigger str16 (schedule|insert|manual), status str16 (queued|running|ok|warning|failed|cancelled|skipped),
    created_at, started_at, finished_at, summary str512, progress int 0-100)

JobLog(id PK, job_id FK index, ts, level str8 (INFO|WARNING|ERROR), message text)

VerifyResult(id PK, job_id FK, night date, drive_id FK nullable, database str128,
             ok bool, restored_name str128, tables_expected int, tables_restored int,
             rows_restored bigint, rows_reference bigint, size_restored bigint, size_reference bigint,
             mismatches text(json list of {table, restored, reference}), detail text, created_at)

Event(id PK, ts, level, code str48, message text)   # persisted copy of syslog events (dashboard feed); keep 5000 newest
```

---

## 5. Service contracts

### 5.1 `events.py`
```python
def event(level: str, code: str, message: str, **fields) -> None
```
Formats `CODE key=value ... message` to logger `"321backup.events"` (which inherits the
syslog handler attached to `"321backup"`), and persists an `Event` row (best effort, never raises).
Levels: `"INFO" | "WARNING" | "ERROR"`.

### 5.2 `jobs.py`
```python
class JobContext:
    job: Job (id, kind...)          # re-fetch via db.session.get when needed
    def log(self, msg, level="INFO") # JobLog row + event(level, f"JOB_{kind.upper()}", msg, job=id)
    def progress(self, pct: int)
    def check_cancel(self)          # raises JobCancelled if cancel requested
class JobCancelled(Exception)
class JobSkipped(Exception)         # handler raises to end job with status 'skipped'

def init_runner(app) -> None        # starts one daemon worker thread consuming a queue
def submit(kind, handler_name, *, drive_id=None, night=None, params=None, trigger="manual",
           dedupe=True) -> Job      # creates Job(queued); if dedupe and an identical (kind, drive_id)
                                    # job is queued/running, returns that job instead (job.deduped=True);
                                    # dedupe="queued" only merges into a queued one; a "running" row this
                                    # process is not running is closed as failed (JOB_LOST) first
def cancel(job_id) -> bool
def register_handler(name, fn)      # fn(ctx: JobContext, **params) -> str|None summary;
                                    # returning normally → ok (or 'warning' if ctx.warned)
def is_busy() -> bool; current_job_id() -> int|None
```
Jobs run **one at a time** (disk-heavy). The worker pushes the app context. On
completion: sets status/finished_at/summary, emits `JOB_DONE`/`JOB_FAILED` event, calls
`kuma.push(...)` for kinds sync|scrub|verify_restore|restore. Recording the end is
retried; if it keeps failing `runner_error()` is set and health() is DOWN. On startup
any job left `running`/`queued` from a previous process is marked `failed`
(`JOB_INTERRUPTED` event) and `watchdog.startup_recovery` runs (§8.3).
Handlers are registered by name in `create_app` (sync.run_sync, scrub.run_scrub, restore.run_verify_restore,
restore.run_restore, drive_manager.run_initialize, source.run_source_check).

### 5.3 `integrity.py`
```python
CHUNK = 4 MiB
def sha256_file(path, cancel_cb=None, progress_cb=None) -> str
def write_sums(dir_path, names: list[str]|None=None) -> dict[str,str]   # writes SHA256SUMS ("<hex>  <name>\n", sorted), returns map
def read_sums(dir_path) -> dict[str,str]|None                          # None if absent; raises ValueError on malformed
def verify_dir(dir_path, expected: dict[str,str], cancel_cb=None, ..., raise_unreadable=False) -> list[str]
    # list of problems ([] = ok); missing/extra/mismatch. With raise_unreadable an OSError
    # raises UnreadableError instead of a problem: scrub and restore use it, because an I/O
    # error (drive pulled, flaky bay) is not proof that a copy is corrupt
def dir_size(dir_path) -> tuple[int,int]                               # (bytes, file_count), regular files only, top-level
```

### 5.4 `pgtools.py` (never needs a running server except functions marked *PG*)
```python
def bin(app, name) -> str                     # PG_BIN_DIR/name if exists else shutil.which(name)
def toc(app, dump_path) -> dict               # runs pg_restore -l; returns
    {"header": {"archive_created", "dbname", "toc_entries", "compression", "dump_version",
                "format", "server_version", "pg_dump_version"},
     "entries": [{"id", "type", "schema", "name", "owner"}...],
     "counts": {"TABLE": n, "TABLE DATA": n, "INDEX": n, ...}}
    # raises PgToolError(stderr) on failure
def full_read(app, dump_path, cancel_cb=None) -> None   # pg_restore -f /dev/null <dump>; raises PgToolError
def export_table_csv(app, dump_path, schema, table) -> Iterator[bytes]
    # pg_restore -a -n schema -t table -f - ; parse COPY ... FROM stdin; block; convert
    # COPY text format (tab sep, \N null, backslash escapes) → CSV rows (header from column list)
def check_globals(path) -> list[str]          # globals.sql non-empty and contains "CREATE ROLE"; returns problems
# PG (local cluster):
def psql_conn_args(app) -> list[str]          # -h/-p/-U from LOCAL_PG_* ; host empty → omit -h
def run_sql(app, dbname, sql, ...) -> list[tuple]   # via psql -XAt -F '\x1f'; raises PgToolError
class PgToolError(Exception)
```

### 5.5 `source.py`
```python
NIGHT_RE = r"^\d{4}-\d{2}-\d{2}$"
def parse_refresh_log(path) -> dict[str(date), str]   # date → done|failed|running ; from
    # "<ts> === refresh start -> <root>/<date>" ... "=== refresh done" / "ERROR:" lines (last run wins)
def scan(app) -> list[SourceNight]     # upsert catalog from SOURCE_ROOT; re-check a night only if dir mtime/size changed
def check_night(app, night: SourceNight, ctx=None) -> list[str]
    # problems: no .dump files, globals invalid, pg_restore -l fails, full read fails (ALWAYS, whatever
    # FULL_READ_VERIFY says), TABLE entries but no TABLE DATA (schema-only), SHA256SUMS mismatch.
    # If SHA256SUMS absent and night is complete → app computes sums into the *catalog* (not written
    # to /home/pgbackups; sums_origin='app'); stored in SourceNight.detail JSON {"sums": {...}}.
    # Earlier sums of a rewritten night go to detail["sums_history"] (kept also while the night is
    # running or after its folder is gone); NIGHT_CHANGED_ON_HEADSET when a drive holds a copy.
    # A dump < 50% of the previous valid night's size → warning + NIGHT_SHRUNK.
def sums_known(night_row, sums) -> "current"|"earlier"|None   # used by restore trust and adoption
def eligible_nights(app) -> list[SourceNight]   # valid and (log_status=='done' or not REQUIRE_REFRESH_DONE), newest first
def run_source_check(ctx) -> str                 # job handler
```

### 5.6 `drives/base.py`
```python
@dataclass
class DeviceInfo:
    key: str            # stable id for this physical device in this session: serial or path
    dev_path: str       # /dev/sdX (linux) or sim dir
    part_path: str|None # partition carrying the fs (/dev/sdX1) or None
    serial: str; model: str; size_bytes: int
    fs_type: str|None; fs_label: str|None; fs_uuid: str|None
    mountpoint: str|None; bay: str|None
    @property is_321(self) -> bool   # fs_label startswith "321B-"

class DriveBackend(ABC):
    def list_devices(self) -> list[DeviceInfo]
    def mount(self, dev: DeviceInfo) -> str          # returns mount path; idempotent
    def unmount(self, dev: DeviceInfo) -> None       # sync + umount; idempotent
    def initialize(self, dev, name, erase_foreign=False) -> None  # wipe, GPT, one ext4 partition label 321B-<name>,
                                                     # chown; without erase_foreign the disk must be really empty
    def probe_marker(self, dev) -> dict|None         # read the marker WITHOUT a read-write mount (debugfs -c)
    def fsck(self, dev) -> (exit_code, output)       # e2fsck -p on the unmounted fs; >= 4 needs a person
    def statvfs(self, mount_path) -> tuple[int,int]  # (fs_total_bytes, fs_free_bytes)
```
DeviceInfo also carries `vendor`, `by_path` (the dock pin matches it; sim: the `bay`
file) and `by_id` (linux: the /dev/disk/by-id name passed to `init`).
Linux: `lsblk -J -b -o NAME,PATH,SERIAL,VENDOR,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,HOTPLUG`
(no root; MOUNTPOINT on util-linux without MOUNTPOINTS); candidates = TYPE disk with
TRAN usb, a size > 0, not in DRIVE_EXCLUDE, and **none of whose partitions are
mounted outside /mnt/321backup** (protects system disks). Root ops via
`sudo -n /usr/local/sbin/321backup-helper <verb> <args>`:
`probe <fsdev>` (prints the marker via `debugfs -c`, no mount), `mount <fsdev> /mnt/321backup/<fs_uuid>`,
`umount <mountdir>`, `fsck <fsdev>` (`e2fsck -p`, prints `e2fsck-exit=<n>`),
`init <disk> <name> <owner> <serial|-> <size_bytes> [erase-foreign]` (5 or 6 arguments only).
Helper validates, for every verb touching a device: dev pattern, TRAN=usb, the dock pin
from root-owned `/etc/321backup/helper.conf` (`DRIVE_ALLOWED_PATHS` by-path globs,
`DRIVE_ALLOWED_USB_IDS` vendor:product, `DRIVE_ALLOWED_MODELS` vendor/model globs; all
set keys must match), not a system/swap disk, nothing mounted outside /mnt/321backup, no
holders (dm/RAID/LUKS), label `321B-*` and ext4 for probe/mount/fsck. `init`: the disk
may be named by `/dev/disk/by-id/…` (resolved inside the helper); size and serial
(sanitized the same way as `linux.serial_arg`) must match exactly, `-` only for a disk
without a serial; without `erase-foreign` the disk must have no signature, no
partitions and zeros in its first and last MiB; `wipefs` without `--force` refuses a
busy device. `mount`: /mnt/321backup must be root-owned and not writable by others,
the mount dir must be named after the filesystem UUID, must not be a symlink, is
created with `mkdir` (no `-p`), and mounted with `--no-canonicalize`.
Mount options: `noatime,nodev,nosuid,noexec`.
Sim: each subdir of SIM_DRIVE_ROOT is a device; `size_bytes` file = capacity (default 64 GiB);
`label` file = fs label (absent = blank drive); mount returns `<dir>/fs`; statvfs computes
free = capacity − used bytes under fs. `initialize` wipes `fs/` and writes the label
(refusing a non-empty `fs/` without erase_foreign). `fsck` returns the code in an
optional `fsck_exit` file (default 0) and records the call in `fsck_calls`.

### 5.7 `drive_manager.py`
```python
def poll(app) -> None
    # list_devices; for 321 drives read marker (mount briefly only if Drive unknown or marker not cached:
    #   identify by fs_uuid first — Drive.fs_uuid match means known, no mount needed);
    # update Drive.present/last_seen/device_path/bay; mark others not present;
    # detect newly present drives → event DRIVE_INSERTED; if SYNC_ON_INSERT schedule a sync job
    #   after INSERT_SETTLE_SECONDS (via submit(..., trigger='insert') delayed — scheduler date job);
    # removed → event DRIVE_REMOVED (WARNING if a job was using it).
    # Unknown non-321 devices are kept in an in-memory list for the UI (blank drives).
def current_devices() -> list[dict]   # in-memory snapshot for UI: device + matched Drive id + mounted + busy
@contextmanager
def mounted(app, drive: Drive, *, holder="job"|"request", cancel_cb=None, wait_seconds=900) -> Iterator[str]
    # mount, yield path, always unmount (even on error). Holders of one kind share a mount;
    # a request (explorer) never joins a job's mount (DriveError); a job waits for request
    # holders to let go, so remount() is never defeated by a busy explorer stream.
def remount(app, drive) -> str      # raises DriveError if the cycle cannot really happen (callers
                                    # must treat the data as unverified, never re-read the old mount)
    # Locking: mounted()/remount()/_release() take _lock only to decide and to publish. fsck, probe,
    # mount and umount run without it; the drive's _MountRec stays in _mounted with ready=False
    # meanwhile (requests refuse, jobs wait). current_devices()/is_mounted() never take _lock.
def held_by_request(drive) -> bool
def read_marker(mount_path) -> dict|None; write_marker(mount_path, drive) -> None
def run_initialize(ctx, device_key, name, notes="", force=False, expect=None, erase_foreign=False) -> str
    # job handler: requires device present, on the pinned dock, not conflict/duplicate, and
    # NOT a 321 drive unless force; `expect` ({serial,size_bytes,dev_path,fs_uuid,model,kind}
    # the operator confirmed) must still match at run time; initialize, mount, write marker
    # + dirs, create Drive row
def drive_root(mount_path, create=False) -> str   # <mount>/321backup ; nights at <root>/nights/<YYYY-MM-DD>/
def nights_dir(mount_path, create=False) -> str; night_dir(mount_path, night) -> str
    # all three refuse symlinks / non-directories / paths resolving outside the mount (DriveError)
def safe_to_remove(drive) -> bool   # present and not mounted and not used by running/queued job
```
Marker `/.321backup/drive.json`: `{"uuid","name","created_at","app":"321Backup","format":2,"install_id","fs_uuid"}`
(format 1 is still read and upgraded on the next mount). See §8 for identity, dirty
flag, unsafe removal and repair.

### 5.8 `sync.py`
```python
@dataclass
class Plan: copy: list[date]; prune: list[date]; skipped: list[tuple[date,str]]; reason: str
def plan_sync(fs_total, fs_free, reserve_pct, on_drive: dict[date,int], candidates: dict[date,int]) -> Plan
    # PURE FUNCTION (unit-tested). candidates = eligible source nights not on drive (size bytes).
    # Newest first: for each night n: need = size; while free - need < reserve and exists drive night
    # older than n not already pruned → prune oldest; if still not fits → skip n with reason "no space"
    # and stop (older nights won't fit either without deleting newer). Nights pruned free their size.
def run_sync(ctx, drive_id) -> str   # job handler:
    # 1 source.scan; eligible nights. 2 mount. 3 read drive's nights (dirs + manifest), remove stale *.partial dirs.
    # 4 plan (with Drive.prune_hold set and a non-manual trigger: plan WITHOUT pruning).
    #   if no copy → JobSkipped("nothing new").
    # 5 ONE NIGHT AT A TIME, newest first: prune planned oldest nights only while statvfs says
    #   it does not fit yet (NIGHT_PRUNED); a corrupt copy of the night is deleted first only if
    #   it still does not fit, otherwise it is swapped out at finalize (after the new copy
    #   verified; NIGHT_REPLACED); nights being written/deleted are listed in Drive.repair_nights; copy files to
    #   <night>.partial (chunked, hashed against source sums), write SHA256SUMS, fsync;
    #   unmount+remount (DriveError → copy deleted, failure — never verify via the old mount);
    #   verify_dir, pg_restore -l, full_read if FULL_READ_VERIFY; manifest.json, rename, DriveNight ok,
    #   NIGHT_COPIED, clear prune_hold.
    #   FIRST copy/verify failure → delete .partial, ERROR event, set Drive.prune_hold, STOP (no more prunes).
    #   Not a drive fault (no prune_hold): the drive left the dock (DRIVE_REMOVED_DURING_JOB, "…
    #   incomplete. Put <drive> back in the dock to repair it") or the night left headset mid-copy.
    #   reconcile: an adopted night folder whose sums differ from headset's same night is corrupt
    #   (origin "adopted"); a <night>.partial WITH manifest.json is re-verified in full and put in
    #   place (NIGHT_RECOVERED); a <night>.replaced is deleted once <night> exists, else moved back.
    #   _finalize: existing bad <night> → <night>.replaced, .partial → <night>, then delete .replaced.
    #   ENOSPC/EDQUOT during a copy → "<drive> is full", SYNC_NO_SPACE, no prune_hold.
    #   A bad copy older than every good night is made prunable (pruned first) when the plan
    #   would otherwise prune a good night (OPS-1).
    # 6 update Drive.last_sync_*, used/free; then if scrub due → submit scrub job.
```
`manifest.json`: `{"night","source_host","source_path","copied_at","verified_at","files":{name:{"size","sha256"}},
"databases":[...], "toc":{db:{"server_version","pg_dump_version","table_count","archive_created"}}, "app_version", "format":1}`.

### 5.9 `scrub.py`
`run_scrub(ctx, drive_id, nights=None, due_only=False)` mount once, for each night dir (check_nights,
shared with the repair job): a read error aborts with no status change (ReadFailure), and a
night is only recorded corrupt while the drive is still docked; verify_dir vs its SHA256SUMS
and manifest, pg_restore -l, full_read if enabled → DriveNight status ok/corrupt + verified_at; unknown dirs
reported; Drive.last_scrub_at. Corrupt → event ERROR NIGHT_CORRUPT (night is NOT auto-deleted; next sync
re-copies it if still on headset: sync treats `corrupt` nights as missing and deletes the corrupt copy first).

### 5.10 `restore.py`
```python
def run_verify_restore(ctx, night=None, drive_id=None) -> str   # scheduled or manual
    # choose newest DriveNight ok on a present drive (or given); age check vs VERIFY_MAX_AGE_HOURS
    # (night date 02:00 local → now) else JobSkipped/failed with clear reason;
    # mount, verify sums first, then for each db: restore (sidebyside: DROP IF EXISTS <db>_321verify;
    # CREATE DATABASE ... ; pg_restore -d <name> -j RESTORE_JOBS --no-owner? NO — keep owners (roles exist
    # from globals; if a role is missing apply globals.sql first, filtering 'already exists'));
    # compare(restored, reference=<db>), write VerifyResult; drop unless VERIFY_KEEP_DBS. Unmount.
def run_restore(ctx, source: str ('headset'|'drive'), night, drive_id=None, databases=None,
                mode='suffix'|'replace', include_globals=False, hold=False) -> str
    # _trusted_sums: (1) origin "copied" + manifest.json == the one recorded at copy time +
    # manifest sums == SHA256SUMS → trusted whatever headset holds now; (2) else trusted only when
    # SHA256SUMS equals headset's catalog sums for that night, now or in sums_history. Otherwise
    # refused unless allow_untrusted (typed drive name; globals.sql then never applied, include_globals
    # refused). Headset: an unchecked night is checked first; an invalid/running one needs
    # allow_unchecked (typed date). The hold is set only after the night is opened and verified;
    # if this job turned it on and fails before touching a database, it releases it.
    # replace: full_read, rename <db> → <db>_321old, pg_restore --create, drop _321old only on rc 0;
    # any failure drops the half restore and renames _321old back (RESTORE_ROLLBACK_FAILED if that
    # fails). An existing <db>_321old refuses the restore. suffix: free name <db>_rYYYYMMDD[_N].
    # A read error fails the restore without marking the copy corrupt.
def compare(app, restored_db, reference_db, toc) -> dict
    # tables via pg_class relkind in ('r','p') excluding pg_catalog/information_schema;
    # exact count(*) per table in both (quote_ident); pg_database_size both; missing tables;
    # any table restored with 0 rows while the reference has rows ("restored empty", or "no table
    # data in dump" when the TOC has no TABLE DATA for it) → severity failed; a TOC with TABLE
    # entries but no TABLE DATA at all → failed.
def set_hold(app, on: bool, reason="") -> None; hold_status(app) -> dict
    # never overwrites/deletes an existing file that is not a hold flag; refuses paths inside
    # SOURCE_ROOT / MOUNT_ROOT / SIM_DRIVE_ROOT or onto the app DB
def refresh_conflict(app, now=None) -> str|None
    # 01:45 until today's refresh is logged finished: verify restores are skipped/stopped and
    # replace restores refused (they would race refresh-test-db.sh over the same databases)
```
Identifier safety: db names only from the dump file names / TOC and must match `^[A-Za-z0-9_\-]{1,63}$`;
always double-quote identifiers in SQL; never interpolate user text into shell (use argv lists).

### 5.11 `kuma.py`
`push(app, status: 'up'|'down', msg: str, ping_ms=None)` GET `<KUMA_PUSH_URL>?status=..&msg=..&ping=` via
urllib (no extra deps), in a short-lived thread joined for at most PUSH_DEADLINE (10 s), body read with a
deadline; while MAX_HANGING (2) abandoned requests still hang, pushes are skipped; never raises. `health(app) -> (ok: bool, msg)`; `heartbeat(app)`;
`push_after_job(app, job)` (called by jobs._finish): pushes health()'s status with the job result in the
message — job pushes and heartbeats always agree. health() also covers corrupt copies and failed scrubs,
a failed sync of any trigger (it stops counting once that drive has a later good sync), and every
`alerts.collect()` item marked `down` (§8.4). A newest night that `scan()` is checking right
now (`source.checking_nights()`, refresh done) is a note, not "invalid"; a check that crashed is. Pushes never follow redirects and never pass on a
response body (only Kuma's JSON `msg`).

### 5.11a `ntfy.py`
Critical alerts only (syslog keeps getting everything). `check(app)` (scheduler `ntfy_check`, every
60 s) takes `kuma.core_problems()` (health() without the alerts) plus every `alerts.collect()` item with
`down` or `notify` (drive away too long, `usage.offsite_problem()`, sync retries used up), keyed by
`problem_key()` (text with dates and durations replaced). A problem is sent after it is seen in 2 checks
in a row, again every NTFY_REPEAT_HOURS ("Still: …"), and "Resolved: …" (priority low) after it is gone
for 2 checks. Sent problems are kept in AppSetting `_NTFY_STATE` (JSON), so restarts neither repeat nor
forget; a failed send is retried at the next check. More than 4 at once: 3 single messages and one
summary. `events.event()` hands ERROR events of `ntfy.EVENT_CODES` (one-off failures no lasting problem
reports) to a queue with one sender thread. Sends are POSTs to the topic URL (title/priority/tags as query
parameters, the text as the body), with kuma's deadline helper (own abandoned-thread pool), no redirects,
and only ntfy's JSON `error` passed on. A failing send shows the banner "ntfy unreachable".

### 5.12 `scheduler.py`
APScheduler BackgroundScheduler jobs: `drive_poll` (interval DRIVE_POLL_SECONDS), `daily_sync`
(cron DAILY_SYNC_TIME → source check then a sync job per present 321 drive), `weekly_verify`
(cron VERIFY_DAY VERIFY_TIME), `kuma_heartbeat` (interval), `ntfy_check` (every 60 s), `events_trim` (daily, also
`health.trim_snapshots()`), `smart_daily` (cron SMART_DAILY_TIME while SMART_ENABLED → `health.daily()`).
`reschedule(app, key)` called by settings_service on change. Must run in exactly one process
(gunicorn --workers 1). Local time for cron = host local time. `daily_sync` records its run
(AppState `last_daily_sync_at`), reports a failed/missing 02:00 refresh (REFRESH_PROBLEM), skips
drives whose filesystem is on two devices, and warns when a drive's sync could not be queued
because a job for it is still running. `problem()` / `restart()` serve the watchdog (§8.3).

---

### 5.13 `identify.py` and `take.py` (0.2.3)

The dock has no enclosure/SES interface, so bay lights cannot be set; reading a disk
lights its bay. `identify.start_identify(app, device_key, seconds=None, client=None)`
runs `backend.identify_process(dev, seconds, on_ms, off_ms)`: linux →
`sudo -n 321backup-helper identify <disk> <seconds> <on_ms> <off_ms>` via `Popen`
(`start_new_session=True`, so sudo relays SIGTERM; stdout piped for the helper's
"blinking" line, stderr piped, read on reap); sim → None, the state is only recorded.
One identify at a time (a new one stops the old). The state is published as
`starting` BEFORE the helper starts, so `stop_*` during the helper's checks stops it;
start then waits (≤ 6 s) for "blinking" or exit (a process without a stdout pipe gets
1.5 s), re-runs the busy check, and only then clears `starting`. 429 while a start is
in progress or within `MIN_START_INTERVAL` (2 s) of the last one. Expiry uses
`time.monotonic()`. The state is a module global: gunicorn runs `--workers 1`.
Refused (`IdentifyError`, 409) when the device is `outside_dock`, or its drive has a
running/queued job, is mounted (`drive_manager.is_mounted`), or an initialize job
targets the device. Stopped by `stop_for_drive` in `drive_manager.mounted()` (any
holder), `stop_for_job` in `jobs.run_job_now` (job.drive_id, or initialize's
device_key), `check_poll` in every dock poll (device gone, its drive in the busy
set, or a queued/running initialize job for the device) and `atexit` (`shutdown`). Stopping SIGTERMs sudo and waits ≤ 3 s, then SIGKILLs
sudo (the helper then ends by itself within `seconds`). A finished helper is reaped by
`status()` / the poll; no thread is started. INFO `DRIVE_IDENTIFY` with `client`
(persisted at most once a minute). A helper that exits non-zero after "blinking" sets
`last_error()` (10 min; `/api/status` `identify_error`) and logs WARNING
`DRIVE_IDENTIFY_FAILED`.

Helper verb `identify` (read-only): validates `valid_disk`, integer bounds
(1..300 s, 100..5000 ms), block device of TYPE disk, `refuse_if_protected`,
`check_dock_disk`, size from `/sys/block/<disk>/size` — under the helper flock, which
identify waits for at most 3 s (else "another drive operation … try again in a
minute") — records the disk identity (`stat %t:%T`, `/sys/block/<disk>/diskseq`, lsblk
SERIAL), prints `blinking`, releases the lock (`flock -u 9; exec 9>&-`) and loops at
most ceil(seconds·1000 / (on+off)) cycles, timed by `/proc/uptime` (monotonic). Before
each ON phase: still a block device, same identity, `mounts_on_disk` empty — else it
stops (exit 0). ON = `timeout -k 2 <rest of phase, ≤ on_ms>
dd if=<disk> of=/dev/null bs=1M iflag=direct skip=<random MiB> count=<≤4096> status=none`
until the phase ends; OFF = `sleep off_ms`. Every child runs in the background and the
loop `wait`s for it, so a trapped TERM/INT/HUP interrupts the wait, kills the child and
ends the loop (no stray dd); an EXIT trap kills any child left. A disk that vanishes
ends the loop; three read failures in a row fail it.

`take.suggest(app)` (GET /api/take-suggestion): over present Drive rows, a drive
qualifies when no job runs on it, its dock device kind is `drive`, no job is queued for
it, it is not busy/mounted, `needs_repair` is false, no `fsck_problem`, no
`prune_hold`, `last_sync_status != failed`, it holds an ok night and its newest night
row is ok, and it was not inserted less than `INSERT_SETTLE_SECONDS` + 15 s ago while
`SYNC_ON_INSERT` (or a repair) is due. Sort key: (not up to date, `inserted_at` or
epoch, name), where up to date = newest ok night ≥ newest valid present SourceNight.
"Longest in the dock" is only claimed when the winner's `inserted_at` is set and
differs from the runner-up's. If the winner is stale but a present drive excluded only
for a temporary reason (job running/queued, mounted, not polled yet, just inserted)
holds the newest night, `wait_for` names it and the reason says to wait (the UI does
not auto-blink). Otherwise a stale winner gets a warning. When no other present drive
can receive tonight's copy (kind `drive`, no `fsck_problem`, last sync not failed),
a "leaves nothing to copy tonight" warning is added. Returns
`{drive: {id, name, bay, device_key, dev_path, newest_night, inserted_at, up_to_date} | null,
source_newest, present, reason, warnings[], others[{drive_id, name, bay, ok, newest_night, reason}]}`.

### 5.14 `health.py` (0.3.0)

Helper: `smart <disk>` — `check_smart_disk` (valid_disk, block device, TYPE disk,
`refuse_if_protected`, `check_dock_disk`, refused while a filesystem of the disk is mounted;
blank/foreign disks allowed) under the helper lock (`flock -w 3`; busy → exit 75, which the
Linux backend raises as `DriveBusyError`), lock released, then `timeout 60 smartctl -x -j -d sat <disk>`; when that
cannot open the disk (exit bits 0–1) or prints no SMART data, once more without `-d`. Output
cut at 4 MiB; the disk identity (dev number, diskseq, serial) must be unchanged afterwards.
`smart-test <disk> short` — same checks, `smartctl -t short -d sat` (fallback without `-d`);
only `short`; the disk identity is checked again afterwards. The app's limit
(`linux.SMART_TIMEOUT` 150 s) is longer than the helper's worst case (3 + 2 × 65 s); on a
timeout `_run` sends SIGTERM (sudo relays it to the helper), SIGKILL 5 s later. Backends: `smart_report(dev) -> dict`, `smart_selftest(dev, "short") -> str`
(base raises DriveError; sim returns `smart.json`, the fixture named in `smart`, or
`samsung_870evo_healthy`, with the device's serial; `smart_error` fails it).

`parse(report) -> dict`: smartctl 7.4 JSON → flat values, None = not reported. Sources in
order: `smart_status.passed`; hours `power_on_time` > devstat page 1 > attr 9; cycles
`power_cycle_count` > devstat > attr 12; wear devstat page 7 *Percentage Used Endurance
Indicator* > 100 − VALUE of the first attribute (177, 231, 233, 202, 169, 173, then any id) whose
NAME is a known wear indicator (`WEAR_NAMES`: Wear_Leveling_Count, SSD_Life_Left,
Percent_Lifetime_Remain, Media_Wearout_Indicator, Remaining_Lifetime_Perc, …; 233 is
Flash_Writes_GiB on Phison and NAND_GB_Written_TLC on WD/SanDisk) (NVMe `percentage_used`); bytes
written devstat *Logical Sectors Written* × logical block size > attr 241/246 by name (LBAs/
Sectors × block, GiB, MiB, 32MiB; NVMe data units × 512000); temperature `temperature.current`
> devstat > attr 190/194 (first number of the raw string), highest from `lifetime_max`, devstat
*Highest Temperature*, 194 "Min/Max", or Samsung 190 (100 − WORST); reallocated 5; pending 197;
uncorrectable 187 > 198 (NVMe media_errors); program fail 181 > 171; erase fail 182 > 172;
runtime bad block 183; used reserve 179; CRC 199; unsafe shutdowns 174 > 192 > 235 (NVMe
unsafe_shutdowns); self-test status / log; error-log count. Integers beyond ±(2^63 − 1) are
None (SQLite INTEGER).

`analyze(s, ref, temp_warn_c, wear_warn_pct, wear_error_pct=95, early_removal, prev, since)` → problems
`{level error|warning|info, code, message, delta}`. `record()` uses as `ref` the newest snapshot
≥ RECENT_DAYS (7) older (else the oldest) for the stored verdict, and the previous snapshot
for events (a delta problem, or a state problem whose code — or the rise it replaces — the
previous snapshot did not have). `SMART_POWER_LOSS` is "info" (event INFO, no verdict)
unless `Drive.unsafe_removal_at` is set (then warning). Pending: 1 sector not in `prev` →
warning `SMART_PENDING_ONE` (MX500 quirk), more, or still there → error `SMART_PENDING`.
Temperature: hot above `temp_warn_c`, and stays hot while `prev` was hot and it is above
`temp_warn_c − 3`. Rise messages name `since` ("since <date of ref>"). Every query of
readings goes through `_readings(drive)`: `drive_health.serial` (normalized, set on record)
equal to the drive's current serial, or NULL; `accept_device` clears the `smart_*` summary
when the serial changes (`forget_summary`). Verdict: any error → fail, any warning → warn, else ok
(unknown when nothing usable was reported). A drive whose JSON serial differs from
`Drive.serial` is not stored (`smart_error`).

Scheduling: `request(app, drive_id, trigger)` → `scheduler.schedule_once(now, auto_read)` (or
`_pending` when no scheduler runs; `run_pending()` in tests). Callers: `drive_manager._poll`
(inserted, non-ambiguous drives), `run_initialize`, `jobs._finish` (kind sync), `daily()`.
`auto_read` skips a drive that is gone/ambiguous; `read_drive` refuses (HealthError 409) a drive
with a running job or mounted (checked again after claiming the device, so a mount reserved
in between wins; `drive_manager._mount_new` in turn waits up to 160 s while
`health.drive_being_read(drive_id)`); automatic reads also refuse while a job runs on another
drive (`dock_busy_reason`, `HealthError(retry=True)`), and a helper busy exit becomes
`HealthError(429, retry=True)`: retried every 15 min up to 24 times, without `_note_failure`
or an event; a drive not yet in the dock check (just initialized) is retried after 20 s.
Automatic reads of a busy drive (409) retry every 30 min up to 6 times. One read per device
at a time, manual reads ≥ 5 s apart (429). `read_device(app, key)` reads any non-outside_dock
dock disk on demand; unregistered disks are only cached in memory (1 h) for `/api/devices`.
`start_selftest` refuses while a job is queued/running, records `smart_selftest_at`, schedules a
read 3 min later.

`forecast(history, rated_bytes, now)`: least squares over (days, wear %) and (days, bytes);
needs ≥ 2 points spanning ≥ 7 days; years left = min of (100 − wear now)/slope and
(rated − written now)/slope; the wear line counts only after a rise of ≥ 2 % or over ≥ 90
days (a single integer step is "rough": used, marked "Roughly … a first estimate", only when
there is no TBW estimate); text "about N years left", "more than 50 years", "not enough
history yet". Rated TBW: `SMART_RATED_TBW` > `RATED_TBW_TB[model]`.

Retention (`trim_snapshots`, daily 04:10): all for 30 days, one per (drive, day) to 730 days,
one per (drive, month) after; `raw` cleared after 30 days except each drive's newest.

`alerts.collect`: `smart_verdict` fail → danger (`down`), warn → warning (not down), only while
SMART_ENABLED; with it off, `Drive.smart_dict()` (used for every badge and the readout) has
no verdict. `take._check`: `smart_passed is False` → not offered; a chosen drive with verdict
fail gets a warning.

### 5.15 `terminal.py` and `terminal_view.py` (0.3.0)

`terminal.start(app)` (from `create_app` when `START_BACKGROUND`, after the watchdog) creates a
`StatusServer` unless `TERMINAL_SSH_PORT` is 0, and registers `stop()` with atexit. The server
runs `asyncssh.listen()` in one daemon thread (`321b-ssh-status`) with its own event loop;
`start()` waits until it listens or failed. Failure (port taken, asyncssh missing, unreadable
host key) → ERROR log + event `TERMINAL_LISTEN_FAILED`, the app runs on; EADDRINUSE (a gunicorn
reload) is retried in the thread with a growing pause for `LISTEN_RETRY_SECONDS` (120)
(`TERMINAL_LISTENING` on success). Any BaseException leaving the loop → `TERMINAL_STOPPED`
(ERROR). `terminal.problem()` (alerts: a warning, not down) is set while the readout should
run but does not; `terminal.check(app)` (watchdog pass) restarts it at most every
`RESTART_SECONDS` (300) → `TERMINAL_RESTARTED`. `stop()` closes sessions (goodbye line),
closes the acceptor and every connection and waits for all of them together (≤ 3 s, then
abort), cancels tasks, closes the loop and the executor. asyncssh's logger is set to WARNING.

Host key: `TERMINAL_HOST_KEY`; created once (ed25519, `O_EXCL`, 0600, dir 0700), reused; an
existing key readable by others is set to 0600.

SSH policy: `begin_auth` → False (no auth, any user); `session_requested` → refused beyond 2
sessions on the connection; else a `StatusSession`, added to `sessions` right there (so
concurrent opens are counted), or a `BusySession` (one line, exit 1) when
`TERMINAL_MAX_SESSIONS` are open; connections beyond 2 × max + 4, or beyond 4 from one
address, are closed; a connection with no open session for 60 s (after login, or after its
last session closed) is closed. `accept_env` = LANG, LC_ALL, LC_CTYPE. Refused:
`subsystem_requested` (sftp), `connection_requested` (-L/-D), `server_requested` (-R), unix
forwarding; `allow_scp=False`, `agent_forwarding=False`, `x11_forwarding=False`,
`line_editor=False`. Keepalive 30 s × 3 (no idle timeout), login timeout 10 s. A session
without a PTY, or with a command, gets `plain_text(snapshot)` and exits 0 (the command is
never run). Input: only q/Q/Ctrl-C/Ctrl-D (quit), p (pause: freeze the log's events only; bays and alerts
stay live; ends after `PAUSE_SECONDS` 60), w (wrap log lines); more than 4 KiB in one second,
or over 1 KiB/s for 2 s → disconnect (window-change, signal and break requests count 8 bytes
each). Window changes are coalesced (one full redraw per 0.1 s). The client's terminal type
appears in `TERMINAL_CONNECT` only if it matches `^[A-Za-z0-9._+-]{1,32}$`.
Output: alternate screen, cursor hidden, autowrap off (so the last column of the last row
never scrolls); restored on exit. A client with over 1 MiB unsent — channel buffer plus the
connection's transport (socket) buffer — is dropped (`conn.abort()`), checked before every
render and write. The refresh loop updates each session in its own try/except (a failure
closes that session only); a done-callback restarts the refresh task if it ends
(`TERMINAL_REFRESH_FAILED`).

Snapshot: one task refreshes every `TERMINAL_REFRESH_SECONDS` while sessions exist, running
`terminal_view.build_snapshot(app)` in a one-thread executor inside an app context
(`db.session.remove()` after). `build_snapshot` uses `api.build_status()` (health, alerts,
devices with drive state and SMART, current/queued jobs, next runs, hold, identify),
`take.suggest`, the newest 150 events and the not-present drives; each part fails into
`errors`. HEALTH: `kuma.health` not ok → down; else any alert → warn; else ok. Bay positions:
`bay_numbers(names)` when all known names are ports 1–4 of one hub (`usb 2-1.N`) or LUNs 0–3 of
one bridge (`… lun N`); else the sorted (natural order) names of the bays seen in the dock
(remembered in `app_state` `dock_bay_names`, at most 8) plus those registered drives were
last seen in; when that is more than 4 names, only the bays in use; devices beyond 4 are
"extra". Off-site: drives not present whose `fs_uuid` is set (an erased drive's kept record
is not listed). Copy night: the newest `copying <night>` job log line of the running sync.

Events: `TERMINAL_CONNECT` / `TERMINAL_DISCONNECT` INFO with `client=<address>`, always to
syslog, persisted at most once a minute per (client, code).

`render(snapshot, cols, rows, unicode=True, wrap=False, paused=False, color=True, log="small")
-> list[str]`: pure; exactly `rows` lines of exactly `cols` visible cells (size capped at
300×120). Layouts (`layout_for(cols, rows, log)`): bays (≥ 72×16, the default): header bar,
the four bay boxes 2×2 across the full width (a box at least 40 wide inside and under 16
rows tall shows name + badge left, details right; taller boxes stack them, badges on one
row), then up to 3 alert lines, an "Also connected" line and `SMALL_LOG_LINES` (3)
log lines (none with log "off"), key bar; full (log "big" and ≥ 110×30): 2×2 bay boxes in
the left 60 %, alerts box + log box right; compact (≥ 40×10): one line (+ detail line,
+ error line) per bay, alerts, log (3 lines unless "big"); tiny: "make the window bigger".
The log mode is per viewer (`l` cycles small → off → big), starting from `TERMINAL_LOG`. A `_Canvas` of (char, sgr) cells guarantees the width (`put()`
cleans every string itself); SGR only from
`ALLOWED_SGR` (0, 1, 5, 7, 30–37, 40–47, 90–97, 100–107 and their resets). Every data string
goes through `clean()` (drops C0/C1/DEL, Cf/Cs/Co/Cn/Mn/Me, maps wide chars to `?`, and with
ASCII transliterates). ASCII mode (`+ - |`, `#` bars): term dumb/vt52/vt100/vt102/vt220,
LANG/LC_* without UTF-8, user name `ascii`, or `TERMINAL_ASCII`. Sessions keep the last frame
and send only changed lines (`CSI row;1H` + line); full redraw on connect and resize.

## 6. HTTP surface

Pages: `/` dashboard · `/drives` · `/drives/<id>` · `/nights` (coverage matrix night × drive) ·
`/nights/<date>` (+ `?drive=<id>`) explorer · `/jobs` · `/jobs/<id>` (live log) · `/restore` ·
`/verify` · `/settings`.

JSON (`/api`, state-changing requests require `Content-Type: application/json` — CSRF guard
like Leash, since there is no login; plus a `TRUSTED_HOSTS` Host allowlist on every request,
Origin/Referer must be trusted on writes, and `Sec-Fetch-Site: cross-site` API requests are refused —
see app/routes/guard.py):
```
GET  /api/status                      dashboard summary (drives, current job, last sync/verify, hold, health, alerts)
GET  /api/devices                     dock snapshot (incl. blank drives)
GET  /api/drives, /api/drives/<id>    drive + nights
PATCH /api/drives/<id>                {name?, notes?}   (name change also rewrites marker on next mount)
POST /api/drives/<id>/sync            → job
POST /api/drives/<id>/scrub           → job
POST /api/drives/<id>/eject           unmount if mounted and not busy
POST /api/drives/<id>/fsck            → job "Check & repair filesystem" (e2fsck -p, drive idle)
DELETE /api/drives/<id>               forget a drive that is not present
POST /api/devices/initialize          {device_key, name, confirm, force?, confirm_device?} confirm must equal
                                      name; a non-blank device also needs force=true and confirm_device =
                                      its serial (or dev path); the job carries `expect` (identity) and re-checks
POST /api/devices/adopt               {device_key, name, confirm} register an 'adoptable' device (name typed twice)
POST /api/devices/accept              {device_key, confirm=<drive name>} resolve an identity conflict
                                      (refused while the recorded drive itself is in the dock)
GET  /api/identify                    {identify: status|null, last_error}
POST /api/identify                    {device_key | drive_id, seconds?} blink that bay (read-only); 409 busy
POST /api/identify/stop               stop the blink
GET  /api/take-suggestion             "Which drive do I take?" (see 5.13)
GET  /api/drives/<id>/health?days=    {summary, latest (+attributes, selftest), history[{t, wear, written, temp,
                                      hours, verdict}] (≤ 400 points), count, forecast, thresholds, reading, present}
POST /api/drives/<id>/health/read     read SMART now (sync, ~1 s) → {health, summary, message}; 409 not in the
                                      dock / job running / mounted, 429 busy or < 5 s, 502 read failed
POST /api/drives/<id>/health/selftest start the short self-test; 409 while a job is queued/running
POST /api/devices/health/read         {device_key} any dock disk (not stored unless registered); /api/devices and
                                      /api/status carry "smart" per device
                                      429 while a start is in progress / < 2 s after the last one
                                      /api/status has "identify" and "identify_error"; /api/devices has "identify" and a
                                      per-device "identifying" flag
GET  /api/nights                      source nights + per-drive presence
POST /api/source/check                → job
GET  /api/jobs?limit=&kind=, /api/jobs/<id>?after_log_id=   job + incremental log
POST /api/jobs/<id>/cancel
POST /api/verify/run                  {night?, drive_id?} → job
GET  /api/verify                      results
POST /api/restore                     {source, night, drive_id?, databases[], mode, include_globals, hold, confirm}
GET/POST /api/hold                    {on, reason}
GET  /api/explore/toc?night=&db=&drive_id=     TOC JSON (headset copy, or drive copy — mounts drive)
GET  /api/explore/csv?night=&db=&schema=&table=&drive_id=   streamed CSV
GET/PUT /api/settings ; POST /api/settings/syslog/test ; POST /api/settings/kuma/test ; POST /api/settings/ntfy/test
GET  /api/events?limit=
```

---

## 7. Already-written core (authoritative — read the code, it wins over this doc)

* `config.py` — `Development` (SQLite in `devdata/`), `Production`, `Testing` (in-memory SQLite,
  `START_BACKGROUND=False`). App DB is SQLite only.
* `app/__init__.py` — factory; registers blueprints `main_bp` (app/routes/main.py), `api_bp`
  (/api, app/routes/api.py), `explore_bp` (/api/explore, app/routes/explore_api.py),
  `settings_api_bp` (/api, app/routes/settings_api.py); registers job handlers by name:
  `sync.run_sync`, `scrub.run_scrub`, `restore.run_verify_restore`, `restore.run_restore`,
  `drive_manager.run_initialize`, `source.run_source_check`; starts `jobs.init_runner` and
  `scheduler.init_scheduler(app)` when `START_BACKGROUND`.
* `app/models.py` — authoritative columns (note extras vs §4: `SourceNight.present`,
  `Job.handler`, `Job.cancel_requested`, `VerifyResult.reference_name`, `VerifyResult.tables_reference`).
* `app/services/settings_service.py` — `SETTINGS_SCHEMA`, `SCHEMA_MAP`, `validate`, `update_setting`
  (raises ValueError), `apply_side_effects` (calls `scheduler.reschedule(app)` and
  `drives.reset_backend()`), `all_settings_dicts`, `grouped_settings`.
* `app/services/syslog_service.py` — `apply_syslog_config`, `send_test_message`, `build_frame`.
* `app/services/events.py` — `event(level, code, message="", persist=True, **fields)`, `trim_events()`.
* `app/services/jobs.py` — `JobContext(log/info/warn/error/progress/check_cancel/cancel_requested, .app, .job_id, .job)`,
  `JobCancelled`, `JobSkipped`, `register_handler`, `submit(kind, handler, *, drive_id, night, params, trigger, dedupe)`
  (handler is called as `fn(ctx, **params)` so **params must contain every handler argument**),
  `cancel`, `run_job_now(app, job_id)` (synchronous, for tests), `busy_drive_ids()`, `current_job_id()`, `is_busy()`.
* `app/routes/_helpers.py` — `err`, `parse_night`, `NIGHT_RE`, `DB_NAME_RE`, `DRIVE_NAME_RE`.
* `app/routes/guard.py` — every POST/PUT/PATCH/DELETE under /api must send `Content-Type: application/json`
  (front-end JS must always send a JSON body, `{}` if empty).

---

## 8. Safety and recovery (0.2.0)

### 8.1 Which devices are used

`drive_manager._poll` lists devices and gives each a kind (shown in the dock panel):
`drive` (registered and matching — the only kind used automatically), `blank`,
`foreign`, `unrecognized` (321B label, no readable marker), `adoptable` (valid marker
this install never registered), `conflict` (marker of a registered drive on another
filesystem, or the recorded filesystem with another serial), `duplicate` (two devices
with one filesystem UUID) and `outside_dock` (fails the dock pin). The marker of an
unknown device is read with `backend.probe_marker` (no read-write mount). The only
automatic registration is a marker whose `install_id` is this installation's and whose
`fs_uuid` is the device's (a lost app DB; WARNING `DRIVE_ADOPTED`). `fs_uuid` is never
re-pointed automatically; `POST /api/devices/accept` does it after a typed
confirmation. `_device_for_drive` raises DriveError on ambiguity, a serial mismatch or
a pin failure, so nothing is ever written to a device whose identity is in doubt.
Initialize is refused for `drive`, `conflict`, `duplicate` and `outside_dock`.

### 8.2 Removal while not safe

`Drive.dirty_since` is written at mount (on its own DB connection) and cleared only by
an unmount while the device is still listed. When a present drive disappears and it
was mounted, dirty or referenced by a queued/running job, poll sets
`unsafe_removal_at/detail` and emits ERROR `DRIVE_REMOVED_UNSAFELY`. A sync that fails
because its drive is gone says "<drive> was removed from the dock during the copy —
<night> on <drive> is incomplete. Put <drive> back in the dock to repair it"
(`DRIVE_REMOVED_DURING_JOB`) and does not set `prune_hold`.

### 8.3 Crashes, watchdog, missed runs

`jobs.init_runner` → `recover_interrupted` (jobs → failed, `JOB_INTERRUPTED`) →
`watchdog.startup_recovery`: unmount drives left mounted (`DRIVE_UNMOUNTED_AT_START`,
dirty flag kept), `drive_manager.mark_startup()` (the first poll treats docked drives
as inserted: repair + sync), and an ERROR `HOLD_LEFT_SET` (interrupted restore) or
WARNING `HOLD_STILL_SET` when the refresh hold is still set — it is never cleared
automatically. `watchdog.start` runs a thread (every 60 s) that restarts a dead job
worker (`WATCHDOG_WORKER_RESTARTED`) or a stopped/stalled scheduler
(`WATCHDOG_SCHEDULER`, plus a direct DOWN push to Kuma) and reports jobs running longer
than `JOB_STUCK_HOURS` (`JOB_STUCK`, once), and schedules a catch-up of the daily sync
90 s after start-up when its last slot was missed (`DAILY_SYNC_CATCHUP`).
`watchdog.refresh_problem` reads the refresh log: from 03:15 today's run must exist
(unless the hold is set) and not have failed; from 08:00 it must have finished.
Night folders dated after tomorrow are ignored (`NIGHT_FUTURE`).

### 8.4 Repair

`drive_manager._insert_sync` queues `repair.run_repair` before the insert sync when a
drive has `unsafe_removal_at`, `dirty_since` or `repair_nights`. Any mount of a dirty
drive first runs `fsck_device` (e2fsck -p): exit ≤ 2 clears the flag (WARNING
`DRIVE_FSCK_REPAIRED` when something was fixed), exit ≥ 4 sets `fsck_problem` (ERROR
`DRIVE_FSCK_FAILED`) and the drive is refused until a check passes. The repair runs
`sync.reconcile` (verified `.partial` copies are put in place, others removed;
`.replaced` tidied), finishes deleting the nights whose intent was "delete"
(NIGHT_PRUNED), re-verifies the nights whose intent was "write" and the newest one
(corrupt → kept and re-copied by the sync if headset has it), and clears the removal
mark (`DRIVE_REPAIRED`, worded "removed early" or "the app stopped"). `repair.run_fsck`
is the manual action; after a repair with fixes it queues a full scrub. `alerts.collect`
gathers everything that needs a person (removal, fsck, identity, stuck job,
runner/scheduler, refresh, overdue daily sync, hold > 20 h, settings moved to .env,
invalid .env values, FULL_READ_VERIFY off, hold path not in the patched script, syslog
unreachable) for the page banner, `/api/status` and health() (non-DOWN ones are only
shown).

### 8.6 Final red-team fixes (0.2.1)

See docs/HARDENING.md for the scenarios and outcomes. In short: drive-copy trust by
`DriveNight.origin` and the copy-time manifest (DL-1, DL-3); safe replace and suffix
restores, typed overrides for invalid nights and unverifiable copies (DL-2, DL-8);
hold set after the night is verified and released on early failure, and a script
patch that keeps dumping while held (DL-5); schema-only dumps rejected (DL-4);
FULL_READ_VERIFY env-only and always on for the source check (DL-6); crash-safe
replacement of bad copies (DL-7); repair intents (OPS-1); a queued syslog sender
(OPS-2); a Kuma push deadline (OPS-3); no `_lock` across subprocesses (OPS-4).

### 8.5 Request limits

`MAX_CONTENT_LENGTH` = 64 KiB. The explorer runs at most 2 pg_restore processes at once
(429 otherwise) and a CSV export stops after 30 minutes, releasing its mount.
`run.py` listens on 127.0.0.1 unless `FLASK_HOST` is set; the Werkzeug debugger is on
only with `FLASK_DEBUG=1`.
