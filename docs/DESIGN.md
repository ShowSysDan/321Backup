# 321Backup — Design & Module Contract

321Backup is a Flask/Python web app that runs on **headset** (10.201.2.103). It
takes the nightly dump folders written by `refresh-test-db.sh` (02:00) under
`/home/pgbackups/YYYY-MM-DD/` and copies them onto grab-and-go SSDs in a
Blackmagic 4-bay dock, proves every copy is intact and readable, keeps each SSD
filled with as many nights as fit (oldest purged first, 10% reserve), reports
progress to syslog and Uptime Kuma, and can restore any night into headset's
local PostgreSQL for weekly verification or recovery.

No login (for now). Same look and structure as Leash (Bootstrap 5 dark,
vendored assets, settings stored in DB and edited at /settings, syslog test
button, app factory, APScheduler, gunicorn `--workers 1`).

---

## 1. Decisions

| Topic | Decision |
|---|---|
| App DB | **SQLite** at `DATABASE_URL` (default `sqlite:////var/lib/321backup/321backup.db`). Never the Postgres being backed up. `db.create_all()` + additive column helper (no Alembic). |
| What is backed up | The whole night folder from the 02:00 job: `globals.sql`, `<db>.dump` (pg_dump -Fc), any other files. Nothing is re-dumped. |
| When | Daily at **03:30** (setting) to every 321Backup drive in the dock; and **on insert** (after a settle delay) for that drive. |
| Which nights | Every *complete & valid* night on headset that the drive does not already have, **newest first**. If nothing is new → skipped (logged, no error). |
| Space | Keep ≥ **10%** of filesystem size free (setting). To fit a night, delete the drive's **oldest** nights, but never delete a night that is newer than the one being copied. Stop when it cannot fit. |
| Drives | ext4, label `321B-<NAME>`, marker file `/.321backup/drive.json`. Kept **unmounted except while a job is using them**, so they are always safe to pull when no job is running. UI shows “Safe to remove”. Never auto-format; initializing a drive is a manual UI action with typed confirmation. |
| Integrity | SHA-256 per file in `SHA256SUMS` (sha256sum format) + `manifest.json` per night on the drive. After copy: fsync → unmount → remount (drops page cache) → re-hash → `pg_restore -l` → optional full read `pg_restore -f /dev/null`. Only then `.partial` → final name. |
| Scrub | Re-verify every night on a present drive when it was last verified > `SCRUB_INTERVAL_DAYS` (default 30) ago; runs after the sync on insert / daily. |
| Weekly verify restore | Default Sunday **23:00**. Picks the newest night on any present drive, must be ≤ `VERIFY_MAX_AGE_HOURS` (24) old. Restores each db into local PG as `<db>_321verify` (side by side; the live test copy is untouched), compares against the live test copy (`<db>`): exact per-table row counts, table/schema/object counts, db size within tolerance; flags tables present in the dump's TOC but missing/empty after restore. Then drops the `_321verify` dbs (setting to keep). Setting `VERIFY_MODE=replace` instead restores over the test copy (the 02:00 job replaces it anyway). |
| Recovery restore | UI action. Source: a night on headset or a present drive. Target: local PG only, either **suffix** (`<db>_r<YYYYMMDD>`) or **replace** (drop & recreate original names; typed confirmation). Optional globals. Optional **hold flag** that pauses the 02:00 refresh (requires the one-line script patch in docs/SCRIPT_PATCH.md). The app never touches the production cluster; pushing back to production is a documented manual step. |
| Syslog | Settings in UI: enabled, host, port, protocol (udp/tcp), facility, tag (`321backup`), format (rfc3164/rfc5424). Test button. Every job log line goes to syslog. |
| Uptime Kuma | Push URL setting. Each job end pushes `status=up|down&msg=..`. A heartbeat every `KUMA_HEARTBEAT_MINUTES` pushes overall health (down if last daily sync failed, a source night is missing/invalid, last verify failed, or no drive got a fresh night within `KUMA_STALE_HOURS`). |
| Privileges | Service user `backup321`. Mount/umount/mkfs/chown via **`/usr/local/sbin/321backup-helper`** run with sudo (sudoers allows only that binary), strict argument validation. Local PG access as role `backup321` (superuser) over the Unix socket (peer auth). |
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
│   ├── 321backup-helper        # privileged helper (bash or python, root-owned 0755)
│   └── sudoers.321backup
├── docs/DESIGN.md, docs/SCRIPT_PATCH.md, docs/OPERATIONS.md
├── tests/                      # pytest; sim drives; real PG16 where available
└── app/
    ├── __init__.py             # create_app: db, settings, syslog, routes, scheduler, job runner
    ├── __version__.py          # "0.1.0"
    ├── models.py
    ├── routes/
    │   ├── _helpers.py         # err(), json helpers
    │   ├── main.py             # HTML pages
    │   ├── api.py              # /api/* JSON (drives, nights, jobs, actions)
    │   ├── explore_api.py      # /api/explore/* TOC, CSV export
    │   └── settings_api.py     # /api/settings, /api/settings/syslog/test, /api/settings/kuma/test
    ├── services/
    │   ├── settings_service.py # SETTINGS_SCHEMA, load_into_app, update_setting, all_settings_dicts
    │   ├── syslog_service.py   # apply_syslog_config(app), send_test_message(app)
    │   ├── events.py           # event(level, code, **fields) → logger "321backup.events" + persisted
    │   ├── jobs.py             # JobRunner (single worker thread), JobContext, submit(), cancel
    │   ├── kuma.py             # push(app, status, msg), heartbeat(app)
    │   ├── pgtools.py          # binaries, pg_restore -l parse, full-read, CSV export, psql helpers
    │   ├── integrity.py        # sha256 file/dir, SHA256SUMS read/write, verify_dir
    │   ├── source.py           # scan /home/pgbackups, refresh-log parsing, SourceNight catalog
    │   ├── drives/
    │   │   ├── __init__.py     # get_backend(app) → DriveBackend
    │   │   ├── base.py         # DriveBackend ABC + DeviceInfo dataclass
    │   │   ├── linux.py        # lsblk + sudo helper
    │   │   └── sim.py          # directory-backed
    │   ├── drive_manager.py    # poll(), insert detection, mount context manager, initialize
    │   ├── sync.py             # plan + execute copy/prune/verify for one drive
    │   ├── scrub.py            # re-verify nights on a drive
    │   ├── restore.py          # restore night → local PG (verify / suffix / replace), compare
    │   └── scheduler.py        # APScheduler jobs
    ├── templates/              # base, index (dashboard), drives, drive_detail, nights,
    │                           # night_detail (explorer), jobs, job_detail, restore,
    │                           # verify (history), settings
    └── static/css/style.css, static/js/main.js (+ per-page js), static/vendor/*
```

---

## 3. Settings (`SETTINGS_SCHEMA`, groups in UI order)

Each: `key, type (string|int|bool|choice), default, group, label, description, [choices], [sensitive]`.

**Source** — `SOURCE_ROOT`=`/home/pgbackups`; `REFRESH_LOG`=`/var/log/pg-refresh.log`;
`REQUIRE_REFRESH_DONE` bool true (night must have a `=== refresh done` after its start in the log and no `ERROR:` between);
`PG_BIN_DIR`=`/usr/lib/postgresql/17/bin`.

**Drives** — `DRIVE_BACKEND` choice linux|sim (default linux; sim in dev);
`SIM_DRIVE_ROOT`=`/var/lib/321backup/simdrives`;
`MOUNT_ROOT`=`/mnt/321backup`;
`DRIVE_TRANSPORTS`=`usb` (comma list of lsblk TRAN values considered dock drives);
`DRIVE_EXCLUDE`=`` (comma list of serials or /dev names never touched);
`DRIVE_POLL_SECONDS`=10; `INSERT_SETTLE_SECONDS`=30;
`RESERVE_PERCENT`=10; `FULL_READ_VERIFY` bool true.

**Schedule** — `DAILY_SYNC_TIME`=`03:30`; `SYNC_ON_INSERT` bool true;
`SCRUB_INTERVAL_DAYS`=30.

**Verify Restore** — `VERIFY_ENABLED` bool true; `VERIFY_DAY` choice mon..sun default `sun`;
`VERIFY_TIME`=`23:00`; `VERIFY_MAX_AGE_HOURS`=24; `VERIFY_MODE` choice sidebyside|replace;
`VERIFY_KEEP_DBS` bool false; `VERIFY_SIZE_TOLERANCE_PCT`=10; `RESTORE_JOBS`=2;
`LOCAL_PG_HOST`=`` (empty = Unix socket); `LOCAL_PG_PORT`=5432; `LOCAL_PG_USER`=`backup321`;
`HOLD_FLAG_PATH`=`/var/lib/321backup/hold-refresh`.

**Syslog** — `SYSLOG_ENABLED` bool true; `SYSLOG_HOST`=`10.201.2.102`; `SYSLOG_PORT`=514;
`SYSLOG_PROTOCOL` choice udp|tcp; `SYSLOG_FACILITY`=`local0`; `SYSLOG_TAG`=`321backup`;
`SYSLOG_FORMAT` choice rfc3164|rfc5424 (default rfc5424).

**Uptime Kuma** — `KUMA_PUSH_URL` string sensitive (e.g. `http://kuma:3001/api/push/abc123`);
`KUMA_HEARTBEAT_MINUTES`=5; `KUMA_STALE_HOURS`=30.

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
      prune_hold text nullable)  # set after a failed copy: automatic syncs stop pruning (5.8)

DriveNight(id PK, drive_id FK, night date, size_bytes bigint, file_count int,
           copied_at, verified_at, status str16 (ok|corrupt|missing|partial),
           manifest_sha256 str64, detail text)          # unique(drive_id, night)

SourceNight(id PK, night date unique, path str512, size_bytes bigint, file_count int,
            databases text (json list), log_status str16 (done|failed|running|unknown),
            valid bool, checked_at, sums_origin str16 (script|app),  # who wrote SHA256SUMS
            dir_mtime float, detail text)

Job(id PK, kind str32 (sync|scrub|verify_restore|restore|initialize|source_check|eject),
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
                                    # job is queued/running, returns that job instead
def cancel(job_id) -> bool
def register_handler(name, fn)      # fn(ctx: JobContext, **params) -> str|None summary;
                                    # returning normally → ok (or 'warning' if ctx.warned)
def is_busy() -> bool; current_job_id() -> int|None
```
Jobs run **one at a time** (disk-heavy). The worker pushes the app context. On
completion: sets status/finished_at/summary, emits `JOB_DONE`/`JOB_FAILED` event, calls
`kuma.push(...)` for kinds sync|scrub|verify_restore|restore. On startup any job left
`running`/`queued` from a previous process is marked `failed` ("interrupted by restart").
Handlers are registered by name in `create_app` (sync.run_sync, scrub.run_scrub, restore.run_verify_restore,
restore.run_restore, drive_manager.run_initialize, source.run_source_check).

### 5.3 `integrity.py`
```python
CHUNK = 4 MiB
def sha256_file(path, cancel_cb=None, progress_cb=None) -> str
def write_sums(dir_path, names: list[str]|None=None) -> dict[str,str]   # writes SHA256SUMS ("<hex>  <name>\n", sorted), returns map
def read_sums(dir_path) -> dict[str,str]|None                          # None if absent; raises ValueError on malformed
def verify_dir(dir_path, expected: dict[str,str], cancel_cb=None) -> list[str]   # list of problems ([] = ok); missing/extra/mismatch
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
    # problems: no .dump files, globals invalid, pg_restore -l fails, SHA256SUMS mismatch (if present).
    # If SHA256SUMS absent and night is complete → app computes sums into the *catalog* (not written
    # to /home/pgbackups; sums_origin='app'); stored in SourceNight.detail JSON {"sums": {...}}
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
    def initialize(self, dev: DeviceInfo, name: str) -> None   # wipe, GPT, one ext4 partition label 321B-<name>, chown to service user
    def statvfs(self, mount_path) -> tuple[int,int]  # (fs_total_bytes, fs_free_bytes)
```
Linux: `lsblk -J -b -o NAME,PATH,SERIAL,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,HOTPLUG`
(no root); candidates = TYPE disk whose TRAN in DRIVE_TRANSPORTS, not in DRIVE_EXCLUDE,
and **none of whose partitions are mounted outside MOUNT_ROOT** (protects system disks).
Root ops via `sudo -n /usr/local/sbin/321backup-helper <verb> <args>`:
`mount <partdev> <mountdir>`, `umount <mountdir>`, `init <diskdev> <name> <owner> [<serial|-> <size_bytes>]`
(with serial/size the helper refuses unless `lsblk` still reports exactly that disk).
Helper validates: dev matches `^/dev/sd[a-z]+[0-9]*$` (or nvme pattern), mountdir under `/mnt/321backup/`,
name `^[A-Za-z0-9_-]{1,12}$`, disk not holding any mounted fs, refuses if disk is the root/home device.
Mount options: `noatime,nodev,nosuid,noexec`.
Sim: each subdir of SIM_DRIVE_ROOT is a device; `size_bytes` file = capacity (default 64 GiB);
`label` file = fs label (absent = blank drive); mount returns `<dir>/fs`; statvfs computes
free = capacity − used bytes under fs. `initialize` wipes `fs/` and writes the label.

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
def held_by_request(drive) -> bool
def read_marker(mount_path) -> dict|None; write_marker(mount_path, drive) -> None
def run_initialize(ctx, device_key, name, notes="", force=False, expect=None) -> str
    # job handler: requires device present and NOT a 321 drive unless force; `expect`
    # ({serial,size_bytes,fs_uuid,model,kind} the operator confirmed) must still match at run
    # time; initialize, mount, write marker + dirs, create Drive row
def drive_root(mount_path, create=False) -> str   # <mount>/321backup ; nights at <root>/nights/<YYYY-MM-DD>/
def nights_dir(mount_path, create=False) -> str; night_dir(mount_path, night) -> str
    # all three refuse symlinks / non-directories / paths resolving outside the mount (DriveError)
def safe_to_remove(drive) -> bool   # present and not mounted and not used by running/queued job
```
Marker `/.321backup/drive.json`: `{"uuid","name","created_at","app":"321Backup","format":1}`.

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
    # 5 ONE NIGHT AT A TIME, newest first: delete its corrupt copy if any; prune planned oldest
    #   nights only while statvfs says it does not fit yet (NIGHT_PRUNED); copy files to
    #   <night>.partial (chunked, hashed against source sums), write SHA256SUMS, fsync;
    #   unmount+remount (DriveError → copy deleted, failure — never verify via the old mount);
    #   verify_dir, pg_restore -l, full_read if FULL_READ_VERIFY; manifest.json, rename, DriveNight ok,
    #   NIGHT_COPIED, clear prune_hold.
    #   FIRST copy/verify failure → delete .partial, ERROR event, set Drive.prune_hold, STOP (no more prunes).
    # 6 update Drive.last_sync_*, used/free; then if scrub due → submit scrub job.
```
`manifest.json`: `{"night","source_host","source_path","copied_at","verified_at","files":{name:{"size","sha256"}},
"databases":[...], "toc":{db:{"server_version","pg_dump_version","table_count","archive_created"}}, "app_version", "format":1}`.

### 5.9 `scrub.py`
`run_scrub(ctx, drive_id, nights=None)` mount once, for each night dir: verify_dir vs its SHA256SUMS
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
def compare(app, restored_db, reference_db, toc) -> dict
    # tables via pg_class relkind in ('r','p') excluding pg_catalog/information_schema;
    # exact count(*) per table in both (quote_ident); pg_database_size both; missing tables;
    # tables with TABLE DATA in TOC but 0 rows restored while reference > 0.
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
`push(app, status: 'up'|'down', msg: str, ping_ms=None)` GET `<KUMA_PUSH_URL>?status=..&msg=..&ping=` with
3 s timeout via urllib (no extra deps); never raises. `health(app) -> (ok: bool, msg)`; `heartbeat(app)`;
`push_after_job(app, job)` (called by jobs._finish): pushes health()'s status with the job result in the
message — job pushes and heartbeats always agree. health() also covers corrupt copies and failed scrubs,
and a failed daily sync stops counting once that drive has a later good sync.

### 5.12 `scheduler.py`
APScheduler BackgroundScheduler jobs: `drive_poll` (interval DRIVE_POLL_SECONDS), `daily_sync`
(cron DAILY_SYNC_TIME → source check then a sync job per present 321 drive), `weekly_verify`
(cron VERIFY_DAY VERIFY_TIME), `kuma_heartbeat` (interval), `events_trim` (daily).
`reschedule(app, key)` called by settings_service on change. Must run in exactly one process
(gunicorn --workers 1). Local time for cron = host local time.

---

## 6. HTTP surface

Pages: `/` dashboard · `/drives` · `/drives/<id>` · `/nights` (coverage matrix night × drive) ·
`/nights/<date>` (+ `?drive=<id>`) explorer · `/jobs` · `/jobs/<id>` (live log) · `/restore` ·
`/verify` · `/settings`.

JSON (`/api`, state-changing requests require `Content-Type: application/json` — CSRF guard
like Leash, since there is no login; plus a `TRUSTED_HOSTS` Host allowlist on every request,
Origin/Referer must be trusted on writes, and `Sec-Fetch-Site: cross-site` API requests are refused —
see app/routes/guard.py):
```
GET  /api/status                      dashboard summary (drives, current job, last sync/verify, hold, health)
GET  /api/devices                     dock snapshot (incl. blank drives)
GET  /api/drives, /api/drives/<id>    drive + nights
PATCH /api/drives/<id>                {name?, notes?}   (name change also rewrites marker on next mount)
POST /api/drives/<id>/sync            → job
POST /api/drives/<id>/scrub           → job
POST /api/drives/<id>/eject           unmount if mounted and not busy
DELETE /api/drives/<id>               forget a drive that is not present
POST /api/devices/initialize          {device_key, name, confirm, force?, confirm_device?} confirm must equal
                                      name; a non-blank device also needs force=true and confirm_device =
                                      its serial (or dev path); the job carries `expect` (identity) and re-checks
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
GET/PUT /api/settings ; POST /api/settings/syslog/test ; POST /api/settings/kuma/test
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
