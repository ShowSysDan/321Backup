# Changelog

## 0.2.3 — 2026-12-02

### Find a drive in the dock: Identify and "Which drive do I take?"
- **Identify** makes one bay's activity light blink slowly so you can see which SSD it
  is: about 1 s of continuous reading (light on), 1 s without reading (light off), for
  30 s. The dock has no way to set its lights directly; reading the SSD lights its bay.
  It only reads (`dd if=/dev/sdX of=/dev/null iflag=direct` from random places), never
  writes. Buttons on every dock card (blank and foreign SSDs too, to find the blank one
  before initializing it), on the Drives page and on each drive's page, plus a
  *Blinking … Stop blinking* bar on the dashboard. One bay blinks at a time.
- It never gets in a backup's way: a drive that is copying, waiting for a job or mounted
  is refused ("Blue-1 is copying right now — its light is already busy"), and a blink
  stops by itself when a job starts on, mounts or is queued for that drive, when the
  SSD is pulled, and when 321Backup stops.
- **Which drive do I take?** (dashboard) names the drive to take off-site and its bay,
  and starts the blink. It picks a healthy drive that is safe to remove, prefers one
  holding headset's newest night, and among those the one that has been in the dock the
  longest, so drives take turns. If a drive with the newest night is only busy for now
  (copying, verifying, just plugged in), it says to wait for it instead. Otherwise it
  says why for each drive in the dock; taking the last drive that can receive tonight's
  copy is allowed with a warning.
- New settings (Settings → Drives): `IDENTIFY_SECONDS` (30), `IDENTIFY_ON_MS` (500),
  `IDENTIFY_OFF_MS` (3000). Try values by hand with
  `sudo /usr/local/sbin/321backup-helper identify /dev/sdX 20 1000 1000`.
- New helper verb `identify <disk> <seconds> <on_ms> <off_ms>` (read-only, USB disks on
  the pinned dock only, never a system disk). It validates under the helper lock, then
  releases it, so mounts and unmounts of other drives never wait for a light (it waits
  at most 3 s for that lock itself). Before every "on" phase it checks that the SSD is
  still the same disk and that nothing on it is mounted. It is timed by the uptime
  clock and kills a stuck `dd` (`timeout -k 2`). SIGTERM stops it at once and leaves no
  `dd` running.
- New API: `POST /api/identify` (`device_key` or `drive_id`, optional `seconds`),
  `POST /api/identify/stop`, `GET /api/identify`, `GET /api/take-suggestion`;
  `/api/status` and `/api/devices` report the running identify, and `/api/status` why
  the last one ended early. A start is refused (429) while another is starting or
  within 2 s of the last. New events `DRIVE_IDENTIFY` (INFO, with the client address,
  stored at most once a minute) and `DRIVE_IDENTIFY_FAILED` (WARNING).
- New column `drives.inserted_at` (added automatically on start-up): when the drive last
  came into the dock.

Upgrade with `git pull && sudo ./install.sh` (it installs the new helper; the sudoers
rule is unchanged).

## 0.2.2 — 2026-12-02

### The 02:00 refresh script ships with 321Backup
- `deploy/refresh-test-db.sh` is the full refresh script with the `SHA256SUMS` and
  hold-flag additions. During a hold it still dumps and prunes; only the test-database
  rebuild is skipped. A same-day re-run removes the old `SHA256SUMS` first.
- `install.sh` installs it as `/usr/local/bin/refresh-test-db.sh` (root:root 0755) with
  `HOLD=` taken from `HOLD_FLAG_PATH`. It shows the diff and asks first (`--yes`), keeps
  the previous script as `refresh-test-db.sh.pre-321backup`, never replaces it while it
  runs, and checks `/etc/cron.d/pg-refresh`. `--skip-refresh-script` opts out.
- `install.sh` no longer stops on a group-writable checkout (Ubuntu's umask 002 makes
  `git pull` create 775/664 files). It removes group/other write permission across the
  app folder itself and gives root-owned leftovers (a `sudo git pull`) back to the
  service user. Files owned by any other user still stop it.

## 0.2.1 — 2026-12-02

Fixes from the final red-team review (data loss and operations). Upgrade with
`git pull && sudo ./install.sh`; nothing to change by hand except the refresh-script
hold snippet (see below).

### Backups can no longer be lost or locked out
- A drive copy this installation made stays restorable even when headset later
  re-dumps, truncates or deletes that night (the copy-time record is checked first, and
  every set of checksums a night ever had is kept). A rewritten night is reported
  (`NIGHT_CHANGED_ON_HEADSET`) and the drive copy is not replaced.
- Whether a drive copy came from this installation is now stored in its own column
  (`origin`: copied or adopted) and is never changed by a scrub. A night folder found
  on a drive (adopted) is trusted only when its checksums match headset's for that
  night; otherwise it needs a typed confirmation (the drive's name) and its
  `globals.sql` is never applied.
- **Replace restores never drop the live database first.** The dump is read end to
  end, the current database is renamed to `<db>_321old`, and it is dropped only after
  `pg_restore` succeeds; on any failure the original is put back and the job fails.
- A headset night 321Backup found **invalid** (or that is still being written) is only
  restored after a second typed confirmation (the night's date). An unchecked night is
  checked first.
- Suffix restores never drop an earlier recovery: `<db>_rYYYYMMDD_2`, `_3`, … are used.
- The refresh hold is set only once the night has been opened and verified, and a
  restore that fails before changing anything releases the hold it set.
- Schema-only dumps (tables but no table data) make a night invalid; a verify restore
  with a table restored empty fails (Kuma DOWN) instead of warning.
- The check of a new night on headset always reads every dump end to end.
  `FULL_READ_VERIFY` (for copies and scrubs) can only be changed in `.env`, and a
  banner shows while it is off.
- Replacing a bad copy moves it aside as `<night>.replaced` and deletes it only after
  the new copy is in place; a verified copy left unfinished by a crash is re-checked
  and put in place (`NIGHT_RECOVERED`).

### Operations
- A prune interrupted by a crash or a pull is finished by the repair job instead of
  being marked corrupt; a bad copy older than every good night is deleted before any
  good night is pruned. Repair messages say whether the drive was removed early or the
  app stopped.
- Syslog lines go through a bounded queue and one sender thread: an unreachable syslog
  server never slows jobs, pages or the dock poll. "syslog unreachable since …" is shown
  as a (non-DOWN) banner.
- An Uptime Kuma push never takes longer than 10 s (slow or dripping responses are
  abandoned).
- e2fsck, mount and umount no longer run while the drive registry lock is held, so a
  slow USB disk cannot freeze the web pages, the dock poll or health.
- A drive pulled during the verify remount gives the normal "removed from the dock"
  error (no more `KeyError`).
- A full drive (`ENOSPC`) during a copy is reported as "<drive> is full" and no longer
  pauses pruning.
- `.env`: comments must be on their own line (systemd keeps inline comments as part of
  the value). `.env.example` is fixed; such values are refused with a banner.
  A refresh script that checks a different hold path than `HOLD_FLAG_PATH` raises a
  DOWN alert.
- `install.sh` refuses to restart the service while a job is running or queued
  (`--force` to override), stops an old service before taking over its folder,
  refuses root-run files (`install.sh`, `deploy/`) that differ from git or that others
  can write, shows and asks before replacing the installed helper or sudoers rule
  (`--yes` without a terminal), and warns when logrotate would drop the refresh log's ACL.
- `LOCAL_PG_USER` defaults to empty (the service user's own name); messages name
  the real `.env` path.

### Upgrade note: refresh-script hold snippet
The hold check in `docs/SCRIPT_PATCH.md` moved: it now goes **after** the dumps and the
checksum step, and skips only the drop/restore of the test databases, so backups
continue during a long recovery. It also no longer reads the flag through a symbolic
link. If you applied the earlier snippet (before `=== refresh start`), replace it.

### Upgrade note: drive copies made by earlier versions
Rows written before 0.2.1 have no `origin`. They are trusted when their checksums
match headset's catalog for that night (as before), which is the normal case. A copy
of a night that headset has since rewritten needs the typed confirmation once.

## 0.2.0 — 2026-12-02

Safety release after three independent audits (drive identity, remote code execution,
crash and recovery).

### Never takes over a disk it does not own
- A device is only mounted, synced, checked or pruned automatically when it is a
  registered drive whose filesystem UUID (and serial, when both are known) AND marker
  match. Every other device is only listed, as blank, foreign, unrecognized,
  **unregistered** (another install's drive: **Adopt…**, name typed twice),
  **identity conflict** (a copied marker or a drive restored onto a new SSD: confirm
  with the drive's name typed), **duplicate** (a `dd` clone; neither is used) or
  **not on the pinned dock**.
- An unknown drive's marker is read without mounting it (`helper probe`, debugfs).
- Markers are format 2 and carry the installation id (`/etc/321backup/install-id`) and
  the filesystem UUID. Only a marker written by this installation for that exact
  filesystem is re-registered automatically (after losing the app database).
- Initialize re-checks serial, size, /dev path, filesystem and kind right before it
  erases. The helper now accepts only the full form (serial and size required, by-id
  names resolved inside the helper), refuses non-USB disks, disks with holders and,
  without the serial confirmation, any disk with a signature or data at either end.
- Optional dock pin in `/etc/321backup/helper.conf` (`DRIVE_ALLOWED_PATHS`,
  `DRIVE_ALLOWED_USB_IDS`, `DRIVE_ALLOWED_MODELS`), enforced by the helper and shown
  read-only in the app. Empty = any USB disk.
- The helper's mount refuses a symlinked or wrongly named mount folder and a
  `/mnt/321backup` that is writable by others.

### Drive removed too early
- Pulling a drive that is mounted, busy or has a job waiting for it raises an ERROR
  event (`DRIVE_REMOVED_UNSAFELY`), a red banner on every page and Kuma DOWN until it
  is repaired. A sync that loses its drive fails with "… <night> on <drive> is
  incomplete. Put <drive> back in the dock to repair it", without pausing pruning.
- When it comes back, a repair job runs before the sync: `e2fsck -p` if it was not
  cleanly unmounted, unfinished copies removed, the nights being written or deleted
  re-verified (damaged ones marked corrupt, kept and re-copied from headset).
- New drive action **Check & repair filesystem** (`e2fsck -p`, helper verb `fsck`).
  A drive whose errors `e2fsck -p` cannot fix is not used until it is repaired; the
  manual procedure is in docs/OPERATIONS.md.
- Every mount of a drive that was not cleanly unmounted runs `e2fsck -p` first.
- A read error during a scrub or restore no longer marks a night corrupt, and a
  corrupt copy is only replaced once its replacement has been verified.

### Crashes and missed runs
- At start-up: interrupted jobs are reported (`JOB_INTERRUPTED`), drives left mounted
  are unmounted, docked drives are repaired if needed and synced, and a refresh hold
  that is still set is reported loudly (never cleared silently).
- Watchdog: restarts a dead job worker or a stopped scheduler (and pushes DOWN to
  Kuma), reports jobs running longer than `JOB_STUCK_HOURS` (new setting, 6 h).
- A job whose end cannot be recorded is retried, then reported; such a row no longer
  absorbs later syncs.
- A missed 03:30 daily sync runs shortly after start-up; health reports a daily sync
  that is overdue.
- The 02:00 refresh log is checked: a failed, missing or unfinished run of today is
  an event and a health problem (not while the refresh is held on purpose).
- Health now also counts failed insert and manual syncs, and a hold older than 20 h.
  A drive pulled and put back during a sync gets a fresh sync.
- Night folders dated in the future are ignored.

### Security (no login)
- Paths, programs, the drive backend and filters, the local PostgreSQL connection,
  `HOLD_FLAG_PATH`, syslog host/port and the Kuma push URL can no longer be changed
  over the web: they come from `.env` in the app folder and are shown read-only. Values
  stored in the database by 0.1.0 are ignored (banner). Refused attempts and accepted
  changes are logged with the client address.
- `DRIVE_TRANSPORTS` accepts only `usb`; the linux backend always mounts under
  `/mnt/321backup`; `DRIVE_BACKEND=sim` is refused in production unless
  `ALLOW_SIM_BACKEND=1`.
- PostgreSQL programs are only run when they and their folder are not writable by
  other users.
- Kuma pushes do not follow redirects and never return response bodies.
- A drive copy is only restored when its checksums match what 321Backup recorded; an
  adopted or tampered copy is refused.
- Request bodies are limited to 64 KiB; at most two explorer `pg_restore` processes
  run at once; a CSV export stops after 30 minutes.
- `python run.py` listens on 127.0.0.1 and enables the debugger only with
  `FLASK_DEBUG=1`.

### Upgrading from 0.1.0
- Run `sudo ./install.sh` (installs the new helper, `/etc/321backup/helper.conf` and
  `/etc/321backup/install-id`; needs `e2fsck` and `debugfs` from e2fsprogs).
- Move any non-default path, `KUMA_PUSH_URL`, `SYSLOG_HOST`/`PORT` or `LOCAL_PG_*`
  values into `.env` (in the app folder) and restart. The dashboard lists the ones it
  ignored.
- Existing drives keep working; their markers are upgraded on the next mount.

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
  - `StateDirectory=321backup` (0.1.0 only; from 0.2.0 the app runs as your own user from
    its git checkout, see the 0.2.0 upgrade notes);
  - no sandboxing that would break sudo or the drive mounts.
