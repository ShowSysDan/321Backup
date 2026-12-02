# 321Backup

321Backup copies the nightly PostgreSQL dumps on **headset** onto grab-and-go
SSDs, proves every copy can be read back, and restores them into headset's local
PostgreSQL when you need them. It is the "1 copy off-site" part of 3-2-1.

Every night at 02:00, `refresh-test-db.sh` writes `/home/pgbackups/YYYY-MM-DD/`
(`globals.sql` plus one `pg_dump -Fc` file per database) and rebuilds the test
databases from them. 321Backup picks those folders up and does the rest:

* **Copies** each complete, valid night onto every 321Backup SSD in the
  Blackmagic 4-bay dock: daily at 03:30, and whenever a drive is plugged in.
  The newest nights go first.
* **Fills each SSD** with as many nights as fit and keeps 10% free. When space
  runs out it deletes the **oldest** nights first, and never deletes a night to
  make room for an older one.
* **Verifies** every copy from the SSD itself (see [verification levels](#verification-levels)),
  re-checks each drive every 30 days, and restores the newest copy every Sunday at
  23:00 to compare it with the live test databases.
* **Reports** each step to syslog and the overall health to Uptime Kuma.
* **Restores** any night, from headset or from an SSD, into the local PostgreSQL
  for recovery. It never touches the production server.

There is no login. Anyone who can reach the page can use it, so keep port 5321 on
the trusted LAN. The app refuses requests that use an unknown host name
(`TRUSTED_HOSTS`) and state-changing requests that are not same-origin JSON.

---

## Architecture

```
 02:00  refresh-test-db.sh (root, cron)
        │ writes /home/pgbackups/YYYY-MM-DD/{globals.sql, <db>.dump, [SHA256SUMS]}
        │ logs   /var/log/pg-refresh.log  ("=== refresh start -> …", "ERROR:", "=== refresh done")
        │ checks /var/lib/321backup/hold-refresh  (optional patch, docs/SCRIPT_PATCH.md)
        ▼
 ┌───────────────────────────── 321Backup (systemd: 321backup.service, user backup321) ─────────────────────────────┐
 │ gunicorn --workers 1 --threads 8  ──►  Flask app  (pages + /api JSON, no login, Host/Origin guard)               │
 │                                         │                                                                         │
 │  APScheduler (same process)             │  Job runner: ONE worker thread, jobs run one at a time                  │
 │   • dock poll every 10 s ───────────────┼──► sync · scrub · verify restore · recovery restore · initialize        │
 │   • daily sync 03:30                    │       │              │                       │                          │
 │   • weekly verify Sun 23:00             │       ▼              ▼                       ▼                          │
 │   • Kuma heartbeat every 5 min          │  source catalog   drives (mounted only    local PostgreSQL               │
 │                                         │  (read-only scan  while a job uses them)  (psql/pg_restore as role       │
 │  SQLite app DB /var/lib/321backup/      │   of /home/pgbackups)                       backup321, Unix socket)       │
 │  321backup.db: settings, drives,        │                                                                         │
 │  nights, jobs + logs, verify results    └──► syslog (UDP/TCP, RFC 5424/3164)   Uptime Kuma push (GET)            │
 └───────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
        │ sudo -n /usr/local/sbin/321backup-helper mount|umount|init   (the only root command allowed)
        ▼
 Blackmagic dock: /dev/sdX per SSD (TRAN usb) → ext4 "321B-<name>", marker /.321backup/drive.json,
                  nights at /321backup/nights/YYYY-MM-DD/ {files…, SHA256SUMS, manifest.json}
```

* **Why SQLite for the app's own state?** The app has to keep working, and keep
  showing what is on each SSD, when PostgreSQL is broken or in the middle of the
  nightly drop-and-rebuild. Its own records never live in the database it backs up.
* **One worker, one job at a time.** Copies, re-reads and restores are disk-heavy,
  and two jobs must never prune and copy the same SSD at once. The unit file always
  runs gunicorn with `--workers 1`.
* **Drives stay unmounted** except while a job (or the backup explorer) is reading
  them, so a drive the dashboard shows as *safe to remove* can be pulled at any time.

Source layout: `app/services/` holds the logic (`source.py` catalog, `sync.py`,
`scrub.py`, `restore.py`, `drive_manager.py`, `drives/linux.py` and `drives/sim.py`,
`kuma.py`, `scheduler.py`, `jobs.py`), `app/routes/` the pages and JSON API, and
`docs/DESIGN.md` the module contract.

---

## Install on headset

Requirements: Ubuntu, Python 3.10+ with `python3-venv`, `sudo`, `util-linux`,
`e2fsprogs`, `gdisk` (or `parted`), `udev`, and PostgreSQL 17 (client tools in
`/usr/lib/postgresql/17/bin`) with the local test cluster.

```bash
sudo git clone <repo-url> /opt/321Backup      # or copy the folder there
cd /opt/321Backup
sudo ./install.sh
```

`install.sh` is idempotent. Run it again after every update (`git pull`). It:

1. checks the tools above;
2. creates the system user **backup321**, plus `/var/lib/321backup` (SQLite DB and
   hold flag) and `/mnt/321backup` (drive mount points);
3. creates `venv/` and installs `requirements.txt`;
4. creates `.env` if it is missing, with a random `SECRET_KEY`, `FLASK_ENV=production`,
   and `TRUSTED_HOSTS` set to this machine's host names and IP addresses;
5. installs `deploy/321backup-helper` as `/usr/local/sbin/321backup-helper`
   (root:root 0755). This is the privileged helper for mount, umount and initialize,
   and it validates every argument;
6. installs `deploy/sudoers.321backup` as `/etc/sudoers.d/321backup`, after checking
   it with `visudo -cf`. backup321 may run only that helper as root;
7. creates the PostgreSQL role **backup321** (`SUPERUSER`, peer authentication over
   the Unix socket) if it is missing;
8. checks that backup321 can read `/home/pgbackups` and `/var/log/pg-refresh.log`.
   If it cannot, it prints the `setfacl` commands that fix it;
9. writes `/etc/systemd/system/321backup.service` from `deploy/321backup.service`
   (gunicorn `--workers 1 --worker-class gthread --threads 8 --timeout 300`, bound to
   `0.0.0.0:5321`, `StateDirectory=321backup`), then enables and starts it.

Then:

* Open `http://headset:5321/` (or the IP address) and go through **Settings**. Check
  the syslog server, the Uptime Kuma push URL and the schedule. Use the syslog and
  Kuma **Test** buttons.
* Apply the two small additions to `refresh-test-db.sh` described in
  [docs/SCRIPT_PATCH.md](docs/SCRIPT_PATCH.md). They add the hold flag and
  checksums written at dump time. Both are optional, but recommended.
* Put a new SSD in the dock and **Initialize** it from the dashboard. Write its name
  on the drive's label.

Logs: `journalctl -u 321backup` (app and gunicorn) plus syslog (tag `321backup`).
The privileged helper logs with the tag `321backup-helper`.

---

## Settings overview

All settings are stored in the app's SQLite database and edited at **/settings**.
`.env` only holds `SECRET_KEY`, `DATABASE_URL`, `TRUSTED_HOSTS` and the first-boot
seed values.

| Group | Settings (defaults) |
|---|---|
| Source | `SOURCE_ROOT` /home/pgbackups · `REFRESH_LOG` /var/log/pg-refresh.log · `REQUIRE_REFRESH_DONE` on (copy only nights logged `=== refresh done` with no `ERROR:`) · `PG_BIN_DIR` /usr/lib/postgresql/17/bin |
| Drives | `DRIVE_BACKEND` linux (sim for development) · `MOUNT_ROOT` /mnt/321backup · `DRIVE_TRANSPORTS` usb · `DRIVE_EXCLUDE` (serials or /dev names never touched) · `DRIVE_POLL_SECONDS` 10 · `INSERT_SETTLE_SECONDS` 30 · `RESERVE_PERCENT` 10 · `FULL_READ_VERIFY` on |
| Schedule | `DAILY_SYNC_TIME` 03:30 · `SYNC_ON_INSERT` on · `SCRUB_INTERVAL_DAYS` 30 |
| Verify Restore | `VERIFY_ENABLED` on · `VERIFY_DAY` sun · `VERIFY_TIME` 23:00 · `VERIFY_MAX_AGE_HOURS` 24 · `VERIFY_MODE` sidebyside / replace · `VERIFY_KEEP_DBS` off · `VERIFY_SIZE_TOLERANCE_PCT` 10 · `RESTORE_JOBS` 2 · `LOCAL_PG_HOST` empty = socket (only a socket directory or localhost is accepted) · `LOCAL_PG_PORT` 5432 · `LOCAL_PG_USER` backup321 · `HOLD_FLAG_PATH` /var/lib/321backup/hold-refresh |
| Syslog | `SYSLOG_ENABLED` on · `SYSLOG_HOST` 10.201.2.102 · `SYSLOG_PORT` 514 · `SYSLOG_PROTOCOL` udp · `SYSLOG_FACILITY` local0 · `SYSLOG_TAG` 321backup · `SYSLOG_FORMAT` rfc5424 |
| Uptime Kuma | `KUMA_PUSH_URL` (empty = off) · `KUMA_HEARTBEAT_MINUTES` 5 · `KUMA_STALE_HOURS` 30 |

Times are headset's local time.

---

## Verification levels

Each copy is checked several times, from cheap to thorough:

1. **Checksums at the source.** Each night gets a SHA-256 for every file. They come
   from the 02:00 script if it is patched, otherwise 321Backup works them out the
   first time it sees the night. A night whose files do not match, or whose dumps
   `pg_restore` cannot read, is marked *invalid* and is never copied.
2. **Checked while copying.** Each file is hashed as it is copied and must match
   the source checksum.
3. **Read back from the SSD.** After copying, the SSD is unmounted and mounted again.
   This throws away cached data, so the next read really comes from the SSD. Every
   file is hashed again. If the remount is not possible, the copy is treated as
   unverified and deleted.
4. **The dump opens.** `pg_restore -l` reads the table of contents of every dump on
   the SSD.
5. **The whole dump reads (full read).** `pg_restore -f /dev/null` decompresses every
   dump from start to end. This catches a dump that is cut short or damaged in the
   middle. It is on by default (`FULL_READ_VERIFY`).

   Only a copy that passes levels 2 to 5 gets its `manifest.json` and its final
   folder name. A half-finished copy is always a `*.partial` folder, and it is
   removed.
6. **Scrub (re-check).** Every 30 days, each drive in the dock has levels 3 to 5
   repeated for all of its nights. This catches SSDs that go bad on the shelf. A
   damaged copy is marked **corrupt** and is never deleted by the check itself. The
   next sync replaces it while headset still has that night.
7. **Verify restore (weekly).** The newest copy on an SSD in the dock (at most 24 h
   old) is restored into the local PostgreSQL as `<db>_321verify`. It is then
   compared with the live test copy `<db>`: exact row counts for every table, table
   and object counts, and database size within 10%. Tables that should hold data
   but come back empty are flagged too. The `_321verify` databases are dropped
   afterwards. This is the proof that the backup really restores.

---

## Recovery runbook

Use the **Restore** page. It always restores into headset's **local** PostgreSQL.

1. **Choose the night.** Use the newest night that has the data you need. In
   **Nights**, open a night to look inside each dump (schemas, tables, row data as
   CSV) before you restore anything.
2. **Choose the source.**
   * *headset*: the folder in `/home/pgbackups` is used, after it is checked against
     its checksums.
   * *drive*: an SSD in the dock is used. Its copy is re-hashed against its
     `SHA256SUMS` before anything is restored.
3. **Choose the mode.**
   * **suffix** (safe): each database is restored as `<db>_rYYYYMMDD`, next to the
     test copy. Nothing that already exists is touched.
   * **replace**: the test copy `<db>` is dropped and restored over. You must type
     `REPLACE` to confirm. This is refused from 01:45 until the 02:00 refresh has
     finished.
4. **Hold the 02:00 refresh** if the recovery will take longer than until 02:00.
   This needs the script patch. The hold stops the nightly refresh from dropping
   your restored databases. Release it from the dashboard when you are done.
5. Tick **globals** if roles may be missing.
6. Start the restore and follow the job log. Check the data in the restored database.
7. **Getting data back into production is a manual step, on purpose.** 321Backup
   never connects to the production server. Typical routes:
   * a few rows or tables: `pg_dump -t` from the restored database on headset, then
     `psql`/`pg_restore` into production;
   * a whole database: on the production host,
     `psql -f globals.sql` (roles), then `pg_restore -C -d postgres <db>.dump`,
     reading the files straight from the SSD.
8. Release the hold, and drop the `_r` databases you no longer need.

If headset itself is gone, take any SSD to a Linux machine with PostgreSQL 17. The
nights are plain folders in `321backup/nights/`. First run
`sha256sum -c SHA256SUMS` in the night folder, then restore as in step 7.

---

## Uptime Kuma

1. In Kuma, add a monitor of type **Push**. Set its heartbeat interval a bit
   longer than `KUMA_HEARTBEAT_MINUTES` (for example 10 minutes for the default 5).
2. Copy the push URL (`http://kuma:3001/api/push/<token>?status=up&msg=OK&ping=`)
   into **Settings → Uptime Kuma → Push URL**. You can paste it as shown: 321Backup
   replaces `status`, `msg` and `ping`.
3. Press **Test**. The monitor should go green with an `OK: …` message.

321Backup pushes the overall **health** every few minutes and at the end of every
sync, scrub, verify and restore job. A job push uses the same health status and
adds the job's result to the message, so the monitor does not flap. The monitor
goes **DOWN** when:

* the newest night on headset is invalid or its refresh failed, or no good night
  is newer than 30 h;
* a drive's scheduled daily sync failed, until that drive syncs successfully again;
* the last verify restore failed;
* a drive holds a corrupt copy that can still be replaced, or one found in the last
  7 days, or a drive's last scrub failed;
* no SSD received a night within `KUMA_STALE_HOURS` (30 h). This usually means
  nobody has docked an SSD.

If the URL is wrong or Kuma is down, 321Backup only logs it. A Kuma problem never
makes a backup job fail.

---

## Development with simulated drives

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/python -m pytest -q              # the suite uses sim drives and a private PostgreSQL 16 cluster

# Demo data: 5 nights of real dumps, a refresh log, two blank simulated SSDs and a
# throw-away PostgreSQL cluster (it runs as the user pgtest when you are root).
venv/bin/python tests/make_demo_data.py --out devdata --nights 5 \
    --pg-bin /usr/lib/postgresql/16/bin --start-cluster devdata/pgcluster > devdata/demo.env

set -a; . devdata/demo.env; set +a          # first-boot settings (DRIVE_BACKEND=sim, paths, socket)
FLASK_ENV=development SECRET_KEY=dev venv/bin/python run.py   # http://localhost:5321

# stop the demo cluster afterwards
venv/bin/python tests/make_demo_data.py --pg-bin /usr/lib/postgresql/16/bin --stop-cluster devdata/pgcluster
```

With `DRIVE_BACKEND=sim`, every folder in `SIM_DRIVE_ROOT` is one SSD in the dock.
A `size_bytes` file sets its capacity. Deleting a folder, or renaming it to start
with `.`, "pulls" that SSD; creating a folder "inserts" one. A folder with an
`fstype` file (for example `ntfs`) acts as a foreign disk. The development database
is `devdata/321backup_dev.db`.

Further reading: [docs/OPERATIONS.md](docs/OPERATIONS.md) (daily operation and
troubleshooting), [docs/SCRIPT_PATCH.md](docs/SCRIPT_PATCH.md),
[docs/DESIGN.md](docs/DESIGN.md), [CHANGELOG.md](CHANGELOG.md).
