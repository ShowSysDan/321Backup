# Changelog

## 0.7.1 — 2026-12-30

Upgrade: `git pull && sudo systemctl restart 321backup` (no root files changed).

- Fixed: health was reported as DOWN (`newest source night … invalid`) for as long as the
  daily sync was still checking the new night, so a heartbeat in that minute could turn
  Uptime Kuma DOWN every morning at 03:30 although nothing was wrong. A night that is still
  being checked now shows as `checking <night>` in the message; a failed refresh, a night
  whose check fails or breaks off, and a newest good night older than 30 h still report DOWN.
- Settings page and README: set the Kuma monitor's heartbeat interval to about twice
  `KUMA_HEARTBEAT_MINUTES`, never the same value.

## 0.7.0 — 2026-12-21

Upgrade: `git pull && sudo systemctl restart 321backup` (no root files changed).

### Critical alerts to ntfy
- New **Settings → ntfy** group: topic URL (e.g. `https://ntfy.sh/<long-random-topic>` or a
  self-hosted server), optional access token (`tk_…` or `user:password`), priority, reminder
  interval and "resolved" messages. **Send Test** sends a test notification. Off until a
  topic URL is saved.
- Only problems that need a person are sent; syslog still gets everything. That is every
  Uptime Kuma DOWN reason (a failed sync — write/read errors, no space —, corrupt copies,
  a failed scrub or verify restore, stale backups, a failing SSD, a drive removed too
  early, a filesystem that needs repair, stuck jobs, a dead job runner or scheduler...),
  a drive away from the dock too long, sync retries used up, and a few one-off ERROR
  events (a restore rollback that failed, an unmount that failed, a lost job, a watchdog
  restart...).
- A problem is sent once it has lasted a minute (nothing for what fixes itself), again
  every 24 h while it lasts ("Still: …"), and "Resolved: …" follows when it is gone. What
  was sent survives a restart. A failed send is retried every minute and shows the banner
  "ntfy unreachable".
- The topic URL is handled like the Kuma URL: masked on the page, only its host logged,
  changes logged first as `ALERT_DESTINATION_CHANGED`. Moving it to another server clears
  the stored token unless a new one is entered in the same save.

### Drives not rotated off-site
- New `OFFSITE_WARN_DAYS` (Drives, default 7, 0 = off): with two or more drives, a
  warning (banner and ntfy, not Kuma) when the newest night on any drive away from the
  dock is older than that, or every drive has been in the dock that long.

## 0.6.0 — 2026-12-04

Upgrade (one last time the old way, because the systemd unit changes):
`git pull`, then `sudo ./install.sh`. From then on most upgrades are just
`git pull && sudo systemctl restart 321backup`.

### Upgrade by restarting
- The unit now runs `deploy/prestart.sh` before every start, **as the service user**:
  `pip install -r requirements.txt` when it changed (or the venv is missing), missing
  `SECRET_KEY` / `LOCAL_PG_USER` appended to `.env`, `.env` kept 0600, group/other write
  removed from the checkout (umask 002 pulls), `data/` created. The app already updates
  its own database on start. A failure stops the start with a `prestart: FAILED:` line in
  `journalctl -u 321backup`. `TimeoutStartSec=15min` covers a slow `pip install`.
- Root-installed files (helper, sudoers rule, unit, 02:00 refresh script) are still only
  installed by `sudo ./install.sh`, on purpose: the service user can write the checkout,
  so a restart that installed root code from it would let anyone who took over the
  login-less web page become root. The dashboard banner ("root files out of date: run
  sudo ./install.sh") now also covers the unit and the refresh script, not just the
  helper, and the CHANGELOG keeps saying when a version needs install.sh.

### Alert destinations on the Settings page
- `KUMA_PUSH_URL`, `SYSLOG_HOST` and `SYSLOG_PORT` are edited on the Settings page instead
  of `.env`. On the first start of 0.6.0 the values in `.env` are carried over once;
  after that `.env` lines for them are ignored (the log says so; delete them).
- Every change is first logged as WARNING `ALERT_DESTINATION_CHANGED` (with the client
  address) while the old destination is still in effect, so whoever watches the old
  syslog server sees the move. The Kuma push token is never logged, only the host.
- Everything that could run a program, write or delete files, touch a disk or send a
  restore to another server stays `.env`-only.

## 0.5.2 — 2026-12-03

Upgrade: `git pull`, then `sudo ./install.sh` (new helper).

### Fixed
- An encryption or new master key interrupted by a pulled drive, a power cut or a killed
  process (rather than a cancel) could never be resumed: every Resume failed with
  "resuming the encryption of /dev/sdX failed", and the drive stayed unusable. cryptsetup
  marks such a run "requires recovery" and refuses to continue until `cryptsetup repair`
  has replayed its last zone. The helper now runs that recovery (with headset's key)
  before every resume; it does nothing to a run that was stopped cleanly.
- When cryptsetup fails, its own error is now part of the job's message instead of only
  "failed".

## 0.5.1 — 2026-12-03

Upgrade: `git pull`, then `sudo ./install.sh` (new helper).

### Fixed
- A drive pulled or moved to another USB port while it was mounted (for example while
  321backup restarted) could no longer be used: every copy failed with "helper mount
  failed: /mnt/321backup/<uuid> is already a mount point". The kernel keeps the old
  mount of the vanished disk, and only encrypted drives had it cleared. The helper now
  detaches such a dead mount before mounting (it checks that the disk behind it is gone;
  a mount of a disk that is still connected is never touched).

## 0.5.0 — 2026-12-03

Upgrade: `git pull`, then `sudo ./install.sh` (new helper). An encryption or new master
key already running keeps running without progress; the next one shows it.

### Progress for encryption and new master key
- Encrypting a drive and giving it a new master key now report real progress: the job
  page, the jobs list, the dashboard and the SSH status readout show the percentage, GB
  done, speed and the time left ("encrypting: 35% · 175 of 500 GB · 98 MB/s · about
  1 h 10 min left"), and the job log gets a progress line every 10 minutes. Before the
  encryption itself, the filesystem check and shrink are shown as such.
- The helper passes on cryptsetup's own progress (`--progress-json`) through
  `/run/321backup-helper.progress/<device>.json` (sizes, speed and time only; no keys).
  With cryptsetup older than 2.5 the encryption runs without progress.

### Slow USB links
- Each docked SSD's USB link speed is read from the system. A drive connected at USB 2
  speed (480 Mbit/s) gets a **USB 2** badge on its bay and a warning (not a health
  DOWN): copies, scrubs and encryption run at only about 20-35 MB/s there. Use a USB 3
  port (usually blue) and cable, with no USB 2 hub in between.

## 0.4.0 — 2026-12-03

Upgrade: `git pull`, then `sudo apt install cryptsetup-bin` (needed for encryption) and
`sudo ./install.sh` (new helper, sudoers rule and systemd unit). Encryption starts once a
recovery passphrase is set on the new **Keys** page.

### Encrypted drives and the Keys page
- SSDs can be encrypted (LUKS2). Each drive opens with **headset's key** (root-only in
  `/etc/321backup/keys`, used automatically) or the **recovery passphrase** (one for all
  drives, on paper; opens a drive on any Linux computer). New drives are initialized
  encrypted once a recovery passphrase is set (`ENCRYPT_NEW_DRIVES`). Existing drives
  are **encrypted in place** with their backups kept, and an interrupted run resumes
  when the drive is back. Name, UUID and mount folder do not change.
- New **Keys** page: create headset's key, make or enter the recovery passphrase (shown
  once, confirmed by typing its last group), replace headset's key (the previous one is
  kept until every drive has moved), test a passphrase against a docked drive, and the
  key state of every drive.
- Drive page **Encryption & keys** card: key slots, personal keys (add/remove), check
  keys now, **new master key** (in place, resumable; personal keys are removed) and
  **crypto-erase**. The last two ask for the drive name.
- A key check runs on every insert of an encrypted drive, before its copy: it adds
  missing keys, removes replaced ones and saves a header backup
  (`/etc/321backup/luks-headers`). Secrets never reach the database, logs or syslog.
- New helper verbs (keystore-*, recovery-set, luks-*, header-backup, encrypt, reencrypt,
  crypto-erase). probe/mount/umount/fsck/init handle encrypted drives. Long runs hold a
  per-disk lock instead of the global one. `install.sh` checks for `cryptsetup` and
  creates headset's key.

### Reliability sweep (before going live)
- **Memory:** recovery and personal key slots now use argon2id with 256 MiB (was the
  cryptsetup default of 1 GiB, which could push the service into its memory cap and get
  it killed mid-operation). Slots made earlier keep 1 GiB until they are added again.
  systemd unit raised to `MemoryHigh=1536M`, `MemoryMax=2G`. The filesystem check and
  shrink run outside the service's cgroup, so a restart cannot kill them half way.
- **Encryption / new master key:** both can be cancelled (they stop at a cryptsetup
  checkpoint and resume later); a requested encryption of an absent drive can be
  cancelled before it starts. A drive mid re-key is never suggested to take (only
  headset's key opens it until it finishes), and a pending operation is only cleared
  once the recovery passphrase opens the drive again. A busy helper is no longer a
  "key problem": the check is skipped and retried. Rotating or forgetting headset's key
  is refused while any drive is being encrypted or re-keyed.
- **Drives:** a late unmount can no longer unmount a newer mount of the same drive; a
  drive pulled and put back while mounted is always treated as an unsafe removal (and
  repaired), also when the failing job let go of the dead mount first; a busy helper is
  not cached as "cannot read"; stale device-mapper mappings of pulled drives are closed.
- **Jobs and scheduler:** start-up recovery runs on the job thread (not in gunicorn's
  worker boot) and the dock poll and sync retries wait for it; a retry never runs before
  the repair queued for that drive, but is not held back for ever by a failed one; a
  scheduler restart keeps one-shot jobs; the watchdog restarts a stopped scheduler at
  once (only a hung dock poll is throttled); encrypt / re-key jobs are reported stuck
  only after 48 h and never with "restart 321backup" advice; DST-safe time zone lookup
  with a warning when it has to fall back to a fixed offset.
- **Data:** a sync that finds the 02:00 refresh still running re-syncs that drive once
  it has finished (`SYNC_WAITING_FOR_REFRESH`, `SYNC_BEHIND`); leftover `*_321verify`
  databases are dropped at every weekly verify, even a skipped one; manual sync/scrub
  upgrade a queued scheduled one; old events, job logs and visits are pruned
  (retention), with an index on the events table. Drive pages' lifetime visit counts
  cover the retained history (2 years, at least the last 50 visits).
- **Readout / logging:** a port the SSH status readout cannot bind is reported once a day, not every restart;
  the syslog sender thread no longer leaks on settings changes; events written while
  another connection holds the database are deferred instead of stalling for 30 s.

### Drive usage and automatic sync retries
- Each drive's stays in the dock are recorded: inserted / removed events say how long it
  was away or in the dock ("after 3 days 6 hours away"). Drive pages show the history,
  a track record (copies, test restores, drills and real recoveries, failures) and the
  problems with that drive. A drive away longer than `DRIVE_AWAY_WARN_DAYS` (14) is
  flagged (WARNING `DRIVE_AWAY_LONG`).
- A sync that ends partial or failed is retried automatically with a growing wait
  (`SYNC_RETRY_*`), reported to syslog (`SYNC_RETRY_SCHEDULED`, `SYNC_RECOVERED`,
  `SYNC_RETRY_GAVE_UP`).

## 0.3.0 — 2026-12-02

### Drive health (SMART)
- 321Backup now reads each SSD's own health record (SMART) through the dock: when a
  registered drive is inserted or initialized, after every sync, every day at 06:15
  (`SMART_DAILY_TIME`), and on demand (**Read SMART now** on the drive page, **Read
  SMART** on any dock card, blank and foreign SSDs too). Reading is read-only and takes
  about a second. It never happens while a job is running on that drive or it is
  mounted: SATA handles it, but the dock's USB bridge could stumble and break the copy,
  and a reading right after the copy is taken anyway.
- The drive page has a **Health (SMART)** card: the verdict and its reasons, power-on
  time, power cycles, life used, data written against the rated endurance, temperature
  (and highest), reallocated / pending / uncorrectable sectors, link (CRC) errors,
  unexpected power losses, the last self-test, a **life forecast** ("About 40 years left
  at the current rate"), history charts (inline SVG) and the full attribute table.
  Dashboard bay cards and the Drives list show `SMART OK` / `WARN` / `FAIL` with the
  wear. Values a drive does not report show as *not reported*.
- Warnings and errors (events to syslog and the feed, the page banner, Uptime Kuma):
  overall FAILED, a failing attribute or self-test, pending sectors, rising
  uncorrectable errors and ≥ 95 % wear are errors (Kuma DOWN; a drive whose own check
  says FAILED is no longer offered by *Which drive do I take?*). Rising reallocated
  sectors / reserve blocks / program and erase failures / bad blocks, rising CRC errors
  ("check the dock bay or connector"), a temperature above 60 °C and ≥ 80 % wear are
  warnings. A rise of the unexpected-power-loss count is reported as an event ("pulled
  while powered?"): a WARNING that counts against the verdict when it matches a drive
  removed too early, otherwise INFO.
- **Run short self-test**: the SSD tests itself for about 2 minutes; non-destructive.
- New helper verbs `smart <disk>` (`smartctl -x -j -d sat`, once more without `-d` when
  that fails; 60 s limit; output cut at 4 MiB) and `smart-test <disk> short`. Same disk
  rules as `identify` (USB disk on the pinned dock, never a system disk); they wait at
  most 3 s for the helper lock and release it before `smartctl` runs.
- New settings (Settings → Drive health): `SMART_ENABLED` (on), `SMART_DAILY_TIME`
  (06:15), `SMART_TEMP_WARN_C` (60), `SMART_WEAR_WARN_PCT` (80), `SMART_RATED_TBW`
  (0 = by model: Samsung 870 EVO 500GB = 300 TB).
- New API: `GET /api/drives/<id>/health`, `POST /api/drives/<id>/health/read`,
  `POST /api/drives/<id>/health/selftest`, `POST /api/devices/health/read`;
  `/api/devices` and `/api/status` carry a `smart` summary per device; drives carry
  `smart`.
- New table `drive_health` (one row per reading: key numbers plus the trimmed report,
  compressed, about 1 KB) and `drives.smart_*` columns, added automatically on start-up.
  Every reading is kept for 30 days, then one per drive per day for 2 years, then one
  per month (trimmed with the event feed at 04:10).
- New events `SMART_READ`, `SMART_FAILED`, `SMART_ATTR_FAILING`, `SMART_SELFTEST_FAILED`,
  `SMART_PENDING`, `SMART_UNCORRECTABLE_RISING`, `SMART_WORN_OUT`, `SMART_SPARE_LOW`,
  `SMART_MEDIA_RISING`, `SMART_REALLOCATED`, `SMART_UNCORRECTABLE`, `SMART_PENDING_ONE`, `SMART_CRC_RISING`,
  `SMART_POWER_LOSS`, `SMART_HOT`, `SMART_WEAR`, `SMART_OK`, `SMART_SELFTEST`,
  `SMART_READ_FAILED`.
- `install.sh` requires `smartctl` (`apt install smartmontools`) and `timeout`. The docs
  say Debian/Ubuntu: headset runs Debian 13.
- Development: `DRIVE_BACKEND=sim` drives report the real 870 EVO data by default; a
  `smart` file picks another fixture (`app/services/drives/smart_fixtures/`), a
  `smart.json` file any `smartctl -x -j` output, a `smart_error` file a read failure.

### Status readout over SSH
- New read-only status board for any terminal: `ssh -p 5322 status@headset` (any user
  name, no password, like the web page). Landscape layout for 120×34 and larger: a top
  bar with HEALTH (OK / WARN / DOWN, the same as the dashboard and Uptime Kuma), the next
  copy and verify, a refresh hold and the clock; the dock as four bay boxes (2×2) with
  **SAFE TO REMOVE** / **DO NOT REMOVE**, what each drive is doing (progress bar while
  copying), newest night and number of nights, free space, SMART summary, the last error,
  the Identify blink and **TAKE THIS ONE** on the drive *Which drive do I take?* picks;
  alerts and the event log (newest first) on the right; keys and the off-site drives at
  the bottom. Smaller windows get a one-column list; it redraws on resize.
- Keys: `q` quit, `p` pause the log (the bays and alerts stay live; it resumes by itself
  after a minute), `w` wrap long log lines. 16 colors only (PuTTY, Windows
  Terminal, macOS Terminal); plain ASCII boxes for dumb/vt100 terminals, a non-UTF-8
  locale, the user name `ascii`, or the new setting *Plain ASCII boxes*.
- Read-only by design: no commands (a command or `ssh -T` prints one plain-text snapshot
  and exits), no sftp/scp, no port, agent or X11 forwarding. Data is cleaned of control
  characters before it is drawn. At most 8 viewers; keepalives drop dead clients, no idle
  timeout.
- Runs in one thread with its own event loop inside the app (asyncssh); one snapshot per
  refresh for all viewers, only changed lines are sent. If the port is taken, an ERROR
  (`TERMINAL_LISTEN_FAILED`) is logged and 321Backup runs on.
- New settings: `TERMINAL_SSH_PORT` (5322, 0 = off), `TERMINAL_BIND` (0.0.0.0),
  `TERMINAL_MAX_SESSIONS` (8) in `.env`; `TERMINAL_REFRESH_SECONDS` (2) and
  `TERMINAL_ASCII` (off) on the Settings page (new group *Status readout*). Host key
  created once at `data/ssh_host_key` (`TERMINAL_HOST_KEY`).
- New events `TERMINAL_CONNECT` / `TERMINAL_DISCONNECT` (INFO, client address; in the
  feed at most once a minute per client), `TERMINAL_LISTEN_FAILED`, `TERMINAL_STOPPED`,
  `TERMINAL_REFRESH_FAILED` (ERROR), `TERMINAL_LISTENING` (INFO) and
  `TERMINAL_RESTARTED` (WARNING).
- New dependency `asyncssh>=2.14,<3` (installed by `install.sh`). `install.sh` prints the
  ssh command at the end. Limit port 5322 like 5321 if headset is reachable from
  untrusted networks.

### Readout: bays first, for the wall screen
- New default layout: the four bay boxes 2×2 across the full width, alerts (up to 3
  lines) and the newest 3 log lines underneath. Wide, short boxes put the name and a big
  badge on the left and the details on the right; taller boxes stack them with the
  badges lined up. It is used from 72×16 up, so a wide, short screen (lower third of a portrait
  1080p monitor) shows the boxes instead of the one-line list and a big log.
- The drive to take stands out: its badge reads **TAKE THIS ONE / SAFE TO REMOVE** in green
  with a green border; other safe drives are now **blue**, busy ones stay red.
- Badges are a slim band (text with one row above and below) centred in their space, the
  words letter-spaced to fill the width (`S A F E   T O   R E M O V E`) where they fit.
- `l` cycles the log: small → off → big (the previous 2×2 + alerts/log column layout).
  Default per viewer: `TERMINAL_LOG` (Settings → Status readout).
- Long lines in narrow boxes wrap (state, kind, identify) or shorten (nights, space
  legend, SMART) instead of being cut off.

### Readout: more per bay
- Each bay box now shows the oldest night as well as the newest, and a **Space** bar like
  the dashboard's (used / free for backups / reserve, in cyan / green / yellow) with a
  `used … free … rsv N%` legend; the copy progress bar is labelled `Job`. The compact
  layout shows the night range and `used N% free …`.

### Helper out of date
- After `git pull` without `sudo ./install.sh`, SMART reads failed with the old helper's
  usage line. The error now says the helper is older than the app and to run install.sh,
  and a yellow "helper out of date" banner appears whenever `/usr/local/sbin/321backup-helper`
  differs from `deploy/321backup-helper` (real dock backend only; Kuma stays up).

### Review fixes (before release)
- Readout: a client that advertised a huge SSH window and stopped reading could grow the
  service's memory without limit (unsent output in the socket buffer was not counted);
  it is now dropped at 1 MiB. Window changes are coalesced and count as input; the
  viewer limit is counted when a session is opened (concurrent opens could get past it);
  at most 2 sessions per connection and 4 connections per address; idle connections
  without a session are closed after a minute; login timeout 10 s; only
  `LANG`/`LC_ALL`/`LC_CTYPE` are accepted from the client; asyncssh's per-connection
  INFO logging is off and client warnings are rate-limited; the terminal type is shown
  only if it looks like one.
- Readout: `p` pauses only the log; the bays (SAFE TO REMOVE / DO NOT REMOVE) stay live
  and the log resumes by itself after a minute (space no longer pauses). The key bar
  shows `Wrap: off` / `Wrap: on`. Bay numbers come from the hub port / LUN in the bay's
  USB name, or the remembered bay names, so a bay keeps its number. Erased drives'
  records are not listed as off-site.
- Readout reliability: a render error closes only that viewer; the refresh task is
  restarted if it ends (`TERMINAL_REFRESH_FAILED`); a stopped thread is logged
  (`TERMINAL_STOPPED`), shown in a yellow banner and restarted by the watchdog
  (`TERMINAL_RESTARTED`); a taken port (gunicorn reload) is tried again for 2 minutes
  (`TERMINAL_LISTENING`); shutdown no longer waits 5 s per lingering connection.
- SMART: wear is read from the attribute by name (on Kingston/Phison and SanDisk/WD
  drives attribute 233 counts written GiB, not wear). Readings remember the SSD's serial,
  so a drive pointed at another SSD starts a fresh history. A helper busy with another
  drive exits 75 and the reading is retried (no failure). Automatic readings also wait
  while another drive in the dock has a job; a mount waits for a reading in progress;
  the helper refuses `smart`/`smart-test` on a mounted disk and checks the disk again
  after starting a self-test; the app waits longer than the helper's own limits and
  stops it with SIGTERM on a timeout. One pending sector seen once is a warning (MX500
  quirk), an error when it stays. The forecast does not extrapolate a single 1 % wear
  step. Problems name the reading they compare with ("since 2026-11-25"). The
  temperature warning clears 3 °C below the limit. Values beyond 64 bits are "not
  reported" instead of failing the reading. With `SMART_ENABLED` off, no stale verdicts
  are shown. The first reading after initialize was skipped (the dock check had not
  listed the new drive yet); it is now tried again 20 s later, and an insert or after-sync
  reading of a busy drive (a scrub after the sync) every 30 minutes like the daily one.
- systemd unit: `MemoryHigh=1G`, `MemoryMax=1536M` (raised to 1536M / 2G in 0.4.0).
- `APP_START` is stored in the event feed again (it reached only syslog).

Upgrade with `git pull && sudo apt install smartmontools && sudo ./install.sh` (it
installs the new helper and the unit; the sudoers rule is unchanged).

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
