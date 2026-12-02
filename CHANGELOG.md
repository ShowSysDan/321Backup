# Changelog

## 0.1.0 — 2026-12-02

First release.

### Backups
- Catalog of the nightly `refresh-test-db.sh` output in `/home/pgbackups/YYYY-MM-DD/`:
  - refresh-log status per night (done, failed, running or unknown);
  - `pg_restore -l` and a full read of every dump;
  - a `globals.sql` sanity check;
  - SHA-256 sums, either from the patched script (`SHA256SUMS`) or computed once by the app.
  - A check that is cancelled or interrupted is redone on the next scan.
- Sync to grab-and-go SSDs, newest night first, daily at 03:30 and when a drive is plugged in.
  - Each SSD keeps a 10% free-space reserve.
  - The oldest nights are pruned just in time, and never to make room for an older night.
  - Nights are handled one at a time: copy, then unmount and remount (drops the page cache), then re-hash, `pg_restore -l` and a full read. Only then is the copy committed with `manifest.json`.
  - The first failure stops the sync.
  - After a failed copy, automatic syncs of that drive stop pruning until a night is verified again or a manual sync runs.
- Scrub: every night on a docked drive is re-verified every 30 days. Corrupt copies are kept and replaced by the next sync.
- Weekly verify restore (Sunday 23:00):
  - restores the newest SSD copy as `<db>_321verify`;
  - compares exact per-table row counts, table/object counts and size with the live test copy;
  - is skipped when no SSD is docked, and never overlaps the 02:00 refresh.
- Recovery restore from headset or an SSD into the local PostgreSQL only.
  - Modes: suffix (`<db>_rYYYYMMDD`) or replace (typed confirmation).
  - Optional globals.
  - Optional hold flag that pauses the 02:00 refresh (docs/SCRIPT_PATCH.md).
- Backup explorer: the dump table of contents as a schema tree, and CSV export of any table, from headset or an SSD.

### Drives
- Linux backend:
  - `lsblk` discovery of dock drives (TRAN usb);
  - ext4 `321B-<name>` filesystem with a marker file;
  - drives mounted only while in use;
  - privileged helper `321backup-helper`, the only sudo command allowed.
- Initialize:
  - erasing a foreign disk needs force plus its serial typed out;
  - just before erasing, the job re-checks serial, size, filesystem and kind, and the helper re-checks serial and size.
- Symlinks inside a drive's `321backup/` folders and marker folder are refused.
- The backup explorer and jobs never share a mount. A sync waits for an export to finish, so its remount check is always real.
- `DRIVE_BACKEND=sim`: directory-backed drives for development and tests.

### Monitoring and integration
- Syslog: UDP or TCP, RFC 5424 or 3164, with a test button. Every job log line and event is sent.
- Uptime Kuma push:
  - a health heartbeat;
  - a push at the end of every job, using the same health status so the monitor does not flap.
  - Health covers source nights, daily syncs (cleared by a later good sync), verify restores, corrupt copies, failed scrubs and copy freshness.
- Dashboard, drives, nights coverage matrix, explorer, jobs with live logs, restore, verify history, and settings stored in SQLite and edited in the UI.

### Security (no login)
- `TRUSTED_HOSTS` Host-header allowlist (against DNS rebinding).
- State-changing API calls must be JSON. A foreign `Origin` or `Referer` is rejected, and so are cross-site (`Sec-Fetch-Site`) API requests.
- `LOCAL_PG_HOST` is limited to the local cluster.
- `HOLD_FLAG_PATH` never overwrites or deletes a file that is not a hold flag. It is also refused inside the dump, drive or app-database paths.

### Deployment
- `install.sh`: idempotent. It sets up:
  - the system user, folders and venv;
  - `.env`;
  - the helper and sudoers (checked with `visudo -cf`);
  - the PostgreSQL role;
  - read-access checks;
  - the systemd unit.
- `deploy/321backup.service`:
  - gunicorn `--workers 1 --worker-class gthread --threads 8 --timeout 300` on port 5321;
  - `StateDirectory=321backup`;
  - no sandboxing that would break sudo or the drive mounts.
