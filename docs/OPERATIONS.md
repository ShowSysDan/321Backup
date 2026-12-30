# 321Backup operations

This guide covers day-to-day use on **headset**. For installation, settings and the
recovery runbook, see the [README](../README.md).

## Daily operation

The normal day needs no clicks:

| Time (headset local) | What happens |
|---|---|
| 02:00 | `refresh-test-db.sh` dumps the databases to `/home/pgbackups/YYYY-MM-DD/` and rebuilds the test copies. |
| 03:30 | **Daily sync.** The refresh log is checked (a failed or missing 02:00 run is reported), the source catalog is checked, then every 321Backup SSD in the dock gets the new night(s). A **scrub** is queued for any drive that has not been re-checked for 30 days. If 321Backup was not running at 03:30, the daily sync runs about 90 s after it starts. |
| every 10 s | The dock is polled. A drive that is plugged in is synced after 30 s. |
| every 5 min | Health is pushed to Uptime Kuma. |
| every minute | A watchdog checks that the job runner and the scheduler are alive (and restarts them if not) and looks for jobs that seem hung. |
| Sunday 23:00 | **Weekly verify restore** of the newest SSD copy, compared with the test databases. |

Check the **dashboard** once a day. Look at the health line, the "Last 02:00 refresh"
tile, the last sync of each drive, and the event feed. Each job's full log is under
**Jobs**, and the same lines go to syslog with the tag `321backup`.

Jobs run **one at a time**. A job queued behind a long copy waits; it is not stuck.

## Swapping drives (grab-and-go)

1. Press **Which drive do I take?** on the dashboard. It shows the drive's name and bay
   in large letters and makes that bay's light blink slowly (a ~1 s flash about every 4 s, for
   30 s). Pull the SSD whose light flashes slowly, once every few seconds (a drive that is
   copying flickers fast instead). **Stop blinking** ends it early. If it says to wait
   for another drive, that drive holds the newest night and will be free soon: ask
   again when it is done. (See
   [Finding a drive](#finding-a-drive) for how it chooses.) Any drive whose badge says
   **safe to remove** may be pulled at any time: it is not mounted and no job is using
   or waiting for it.
2. If a drive is **busy** (sync, scrub or restore running), wait, or cancel the job
   on its job page. The drive is unmounted as soon as the job stops. **Eject** on
   the drive's row unmounts a drive that was left mounted, for example by hand.
3. Plug in the drive coming back from off-site. After 30 s it is synced
   automatically (`SYNC_ON_INSERT`), so it catches up on every night it missed that
   is still on headset, newest first.
4. Pulling a drive that is **in use** is reported loudly: a red banner on every page,
   an ERROR in syslog (`DRIVE_REMOVED_UNSAFELY`), Uptime Kuma DOWN, and the job fails
   with "*Blue-1 was removed from the dock during the copy — <night> on Blue-1 is
   incomplete. Put Blue-1 back in the dock to repair it*". The other nights on it are
   not affected. Put the drive back: see [Drive removed too early](#drive-removed-too-early).

New SSD: plug it in. It shows as **blank** in the dock panel; click **Initialize…**,
give it a name (1–12 characters, written on its label too) and type the name again.
An SSD that holds other data shows as **foreign**. To erase it you must also type its
serial number (or its device path), so you cannot erase the wrong disk by accident.
The initialize job checks again, just before it erases anything, that the device is
still the one you confirmed (serial, size, /dev path, filesystem). If you swapped
disks while the job was waiting in the queue, it refuses and erases nothing. The
privileged helper checks serial and size once more as root, refuses anything that is
not a USB disk on the pinned dock, and, for a disk shown as blank, refuses if it finds
any signature or data at either end (then confirm with the serial number).

321Backup **never takes over a disk by itself**. Only drives it initialized (or that
you adopted) are mounted, synced, checked or pruned, and only when both the
filesystem UUID and the marker on the drive match what it recorded. Everything else
is only listed:

| Dock panel shows | Meaning | What to do |
|---|---|---|
| a drive name | A registered 321Backup drive. | Nothing. |
| **Blank drive** | No filesystem, no partitions. | **Initialize…** to use it. |
| **Foreign drive** | Holds other data. | Leave it, or **Initialize…** with its serial to erase it. |
| **Unrecognized 321Backup drive** | `321B-*` label, but no readable marker (damaged, or a half-finished initialize). | **Initialize…** with its serial if it is expendable. |
| **Unregistered 321Backup drive** | A valid 321Backup drive this installation does not know (another 321Backup install, or the app database was lost). | **Adopt…** (type the name twice) to use it with its nights, or erase it. A drive this installation initialized itself is re-registered automatically after a database loss (WARNING `DRIVE_ADOPTED`). |
| **Identity conflict** | Carries the marker of a registered drive but is not the disk recorded for it (a copied marker, or that drive restored onto a new SSD). | If it really is that drive: **This is Blue-1…** and type the name; its nights are re-checked. Otherwise remove it. It can never be initialized from here. |
| **Duplicate drive** | Two devices carry the same filesystem (a `dd` copy). Neither is used. | Remove one. |
| **Not on the pinned dock** | The disk does not match the pin in `/etc/321backup/helper.conf`. | Nothing (it is ignored), or change the pin as root. |

Retiring a drive: unplug it, then use **Forget** on its page. This removes only its
records; the SSD itself is untouched.

## Finding a drive

The dock cannot switch its bay lights on or off for us, but a bay's activity light
comes on while its SSD is being read. **Identify** (light-bulb button on each dock card,
on the Drives page and on a drive's page, also on blank and foreign SSDs) uses that: the
privileged helper reads from the SSD continuously for `IDENTIFY_ON_MS` (500 ms; the dock
keeps its light on for about 1 s at minimum), then pauses for `IDENTIFY_OFF_MS` (3000 ms, light off), for `IDENTIFY_SECONDS`
(30 s). It reads with `dd if=/dev/sdX of=/dev/null iflag=direct` from random places on
the SSD and never writes anything.

* One bay blinks at a time; a new Identify stops the previous one.
* A drive that is copying, waiting for a job or mounted is not blinked (*Blue-1 is
  copying right now — its light is already busy*). A blink stops by itself when a job
  starts on or mounts that drive, when a job is queued for it, when the SSD is pulled,
  and when 321Backup stops. It never holds up a mount or an unmount of another drive.
* Before every "on" phase the helper checks that the SSD is still the same disk
  (device number, kernel disk sequence number, serial) and that nothing on it is
  mounted; otherwise it stops by itself, even if 321Backup lost track of it.
* It times the blink with the system's uptime clock, so a clock change cannot make it
  run longer than `IDENTIFY_SECONDS`.
* If another drive operation holds the helper lock (mount, filesystem check,
  initialize), Identify gives up after 3 s with *try again in a minute*.
* A second Identify within 2 s is refused (*try again in a few seconds*), so the page
  cannot be flooded.
* Each blink is logged as `DRIVE_IDENTIFY` with the address of the browser that asked
  (at most one stored event a minute; syslog gets all). A blink that ends early is
  logged as `DRIVE_IDENTIFY_FAILED` and shown in the yellow bar on the dashboard.

**Which drive do I take?** picks among the registered drives in the dock that are safe
to remove and healthy (no job on or queued for it, not mounted, no repair or filesystem
problem pending, last sync not failed, pruning not paused, newest copy good). It
prefers a drive holding headset's newest valid night, and among those the one that has
been in the dock the longest, so the drives take turns and a drive that just came back
stays for tonight's copy. A drive plugged in less than `INSERT_SETTLE_SECONDS` + 15 s
ago is skipped, because its insert copy is about to start. If a drive holding the
newest night is only busy (copying, verifying, mounted, just plugged in), it says to
wait for that drive and does not blink anything. With no up-to-date drive it offers the
best older one with a warning; with none at all it lists why for each drive. Taking the
last drive that could receive tonight's copy is allowed, with a warning.

**Tuning the blink** (Settings → Drives). Try values by hand first, with the SSD in the
dock and no job using it (`lsblk -o NAME,SERIAL,LABEL,SIZE` to find `sdX`):

```bash
sudo /usr/local/sbin/321backup-helper identify /dev/sdX 20 500 3000    # 20 s, 500 ms on, 3000 ms off
```

Ctrl-C stops it. If the light flickers off during the "on" part, raise
`IDENTIFY_ON_MS`; if the blink is hard to spot, shorten both. The limits are 100–5000 ms
and 1–300 s; the helper refuses anything else.

## Drive removed too early

When a drive leaves the dock while it is mounted, or while a job is using or waiting
for it, 321Backup records it on the drive (`removed too early` on the Drives page) and
reports it until it is fixed. When the drive is plugged in again, a **repair** job runs
before anything else uses it:

1. If the drive was not cleanly unmounted, `e2fsck -p` checks its filesystem first
   (only safe, automatic repairs).
2. Unfinished `*.partial` copies are removed.
3. A night the interrupted job was deleting (pruning) is deleted for good: half a
   night is no backup. A verified copy that was only waiting to be renamed into place
   is re-checked and kept.
4. The nights the interrupted job was writing, and the newest night, are re-verified
   in full. A damaged night is marked **corrupt** and kept.
5. The sync that follows copies every corrupt or missing night again while headset
   still has it. A bad copy is replaced only once its replacement has been verified.
   A corrupt night is otherwise kept for inspection until it is the oldest night on the
   drive and room is needed: a bad copy older than every good night is always deleted
   before any good night is pruned.

The banner and the Kuma problem go away when the repair has finished. If the repair
job fails, its log says why: usually the filesystem needs a manual repair (below).

The same repair runs after 321Backup itself stopped while it was using a drive
(crash, `kill -9`, power cut): at start-up, drives left mounted are unmounted, jobs
that were running are marked failed (`JOB_INTERRUPTED`), and every drive in the dock is
treated as just plugged in.

## Recovering a damaged drive

**Check & repair filesystem** on a drive's page runs `e2fsck -p` on the unmounted
drive. Use it when the drive was pulled while busy, will not mount, or a sync reports
read errors. Exit 0 means clean; 1 or 2 means errors were fixed, and every night on
the drive is then re-checked automatically. Anything worse means `e2fsck` wants a
person: the drive page shows **The filesystem needs a manual repair**, Kuma is DOWN,
and 321Backup does not use the drive until a check passes.

Manual repair (as root on headset, with the drive in the dock and nothing using it):

1. Find the drive's partition: `lsblk -o NAME,LABEL,SERIAL,SIZE,MOUNTPOINTS` (label
   `321B-<name>`). Make sure it is not mounted (`findmnt /dev/sdX1` prints nothing).
2. Look first, change nothing: `e2fsck -fn /dev/sdX1`.
3. Repair: `e2fsck -fy /dev/sdX1`. Files `e2fsck` cannot place end up in
   `lost+found`; 321Backup never uses them.
4. Press **Check & repair filesystem** again. When it reports clean, the drive is used
   again; its nights are re-verified and bad ones replaced from headset.
5. If `e2fsck` cannot repair it, or the SSD keeps failing: copy off any night you
   still need. Mount it read-only (`mkdir -p /mnt/rescue && mount -o ro,noload /dev/sdX1
   /mnt/rescue`), copy the night folders from `/mnt/rescue/321backup/nights/`, check
   each copy with `sha256sum -c SHA256SUMS` inside the folder, then `umount /mnt/rescue`.
   Then retire the drive (**Forget**) or erase it with **Initialize…** (serial
   confirmation) and let the next sync fill it.

Never run `e2fsck` on a mounted filesystem, and never run `mkfs` by hand on a drive in
the dock: use **Initialize…**, which checks that it is the disk you meant.

## What each status means

**Jobs**

| Status | Meaning |
|---|---|
| queued | Waiting for the job before it to finish. |
| running | In progress; the job page shows the log live. |
| ok | Finished, nothing to report. |
| warning | Finished, but something deserves a look (for example a bad copy was replaced, or a verify found small differences). The log has the lines marked WARNING. |
| skipped | Nothing to do: no new night, no SSD in the dock for the verify, or the verify window overlapped the 02:00 refresh. Not an error. |
| failed | Did not do what it should. The summary says why; the log has details. |
| cancelled | Stopped by a user. A cancelled sync leaves no half-copied night. |

**Drive: last sync**

| Status | Meaning |
|---|---|
| ok | Every planned night was copied and verified. |
| skipped | The drive already had everything that fits. |
| partial | Some nights were copied, then a copy or verify failed and the sync stopped. |
| failed | Nothing could be copied (for example the newest night does not fit, or the copy failed). |

**Pruning paused** (drive page): a copy to this drive failed verification. Until
a night is copied and verified again, scheduled and insert syncs do not delete old
nights to make room, so a bad drive, cable or bay cannot eat one good night per day.
Check the hardware, then press **Sync** on the drive page: a manual sync prunes
again.

**Night on a drive**

| Status | Meaning |
|---|---|
| ok | Copied and verified (the *verified* time shows the last check; empty means adopted from a drive's manifest and not yet re-checked on this system). The row also records the *origin*: **copied** by this installation (always restorable), or **adopted** from the drive (restorable without confirmation only while headset's checksums for that night match). A scrub never changes the origin. |
| corrupt | A scrub (or the restore check) found a file that does not match its checksum, or a dump that does not read. The copy is **kept** for inspection. The next sync replaces it if headset still has that night. |
| missing | The drive was re-initialized; the record is kept for history. |

**Night on headset (source)**

| Field | Meaning |
|---|---|
| log done / failed / running / unknown | What the refresh log says about that night: finished cleanly, had an `ERROR:` line, still running, or not in the log. |
| valid | The folder has dumps that `pg_restore` can read end to end, a sane `globals.sql`, and files that match their checksums. Only nights that are valid *and* logged *done* are copied (`REQUIRE_REFRESH_DONE`). |
| sums by script / app | Who wrote the checksums: the patched 02:00 script (best) or 321Backup on first sight. |

**Verify results**: *ok* = all row counts match exactly and the size is within
tolerance. *warning* = differences that testers changing the test copy since 02:00
can explain, or a comparison the 02:00 refresh overlapped (marked *inconclusive*).
*failed* = the restore reported errors, or tables are missing or empty.

**Hold**: the dashboard shows a banner while the 02:00 refresh is held for a
recovery. With the current script patch, nights are still dumped and copied while
held; only the test databases are not refreshed. Release it when the recovery is
finished. A restore that fails before it changed anything releases the hold it set.

**Restores that ask for a second confirmation.** Restoring a headset night that is
**invalid** or still running asks you to type the night's date; restoring a drive copy
321Backup cannot vouch for (adopted, and headset has no matching checksums) asks for the
drive's name. Replace restores never drop the live database first: it is kept as
`<db>_321old` until the restore succeeded and is put back on failure. If a job reports
`RESTORE_ROLLBACK_FAILED`, rename it back by hand:
`psql -d postgres -c 'ALTER DATABASE "<db>_321old" RENAME TO "<db>"'` (after dropping a
half-restored `<db>`).

## Drive health (SMART)

321Backup reads each SSD's own health record when it is inserted, after each sync and
every day at `SMART_DAILY_TIME` (06:15), never while a job is using that drive or while
it is mounted (automatic readings also wait while another drive in the dock has a job,
and try again every 15 minutes). The
verdict is on the dashboard card, the Drives list and the drive page's **Health (SMART)**
card; warnings and errors also go to the banner, the event feed and syslog, and an
error turns Kuma DOWN. "Rose" below means: higher than in the latest reading at least 7
days old, so a warning stays up for a week; the event is sent once, when the reading
first shows the change.

| Message (event code) | What it means | What to do |
|---|---|---|
| **the drive's own health check says FAILED** (`SMART_FAILED`, ERROR) | The SSD itself predicts it will fail. It is no longer offered by *Which drive do I take?*. | Replace it now. Its copies are still verified by checksums, but do not count on it. Initialize a new SSD, let it sync, then **Forget** the old one. |
| **attribute(s) past the failure threshold now** (`SMART_ATTR_FAILING`, ERROR) | A health value fell below the maker's limit. | Replace it. |
| **the last self-test failed** (`SMART_SELFTEST_FAILED`, ERROR) | The SSD found unreadable flash when it tested itself. | Replace it. |
| **N sector(s) are waiting to be reallocated** (`SMART_PENDING`, ERROR: more than one, or one still there at the next reading) | Data in those places could not be read back. | Replace it. Press **Verify files**: a corrupt night is copied again by the next sync. |
| **1 sector is waiting to be reallocated …** (`SMART_PENDING_ONE`, WARNING) | One pending sector, seen once. Some drives (Crucial MX500) report one briefly during background work. | Nothing yet; **Read SMART now** a little later. It becomes an error if it stays. |
| **uncorrectable errors rose** (`SMART_UNCORRECTABLE_RISING`, ERROR) | The SSD could not read back some data, again. | As above. |
| **N % of its rated life is used. Replace this drive** (`SMART_WORN_OUT`, ERROR, from 95 %) | The flash is close to the end of its rated writes. | Replace it. |
| **the flash is wearing out faster: reallocated sectors +N …** (`SMART_MEDIA_RISING`, WARNING) | The SSD replaced worn-out blocks with spare ones; it still works. | Watch it. If it keeps rising week after week, replace it. |
| **N reallocated sector(s)** / **N uncorrectable error(s) recorded** (`SMART_REALLOCATED` / `SMART_UNCORRECTABLE`, WARNING) | Old damage, not growing right now. | Watch whether the number grows. |
| **new link (CRC) error(s): this is the connection, not the SSD** (`SMART_CRC_RISING`, WARNING) | Data was garbled on its way between the SSD and the dock and sent again. | Check the dock bay and the SSD's connector (dust, a loose fit), reseat it, try another bay. Copies are verified, so nothing bad was stored. |
| **lost power unexpectedly — pulled while powered?** (`SMART_POWER_LOSS`: a WARNING event when it matches a drive *removed too early*, else INFO) | The SSD lost power without being told first. It counts against the verdict only when it matches a drive *removed too early*. | If the drive was pulled while it showed **IN USE**, follow [Drive removed too early](#drive-removed-too-early). If it showed **SAFE TO REMOVE**, it was idle and nothing was lost; some SSDs count every pull from the dock. |
| **temperature is N °C** (`SMART_HOT`, WARNING, above `SMART_TEMP_WARN_C`; it clears 3 °C below it) | Too warm. Heat shortens flash life. | Give the dock air (not on top of the server, nothing on it). |
| **N % of its rated life is used. Plan its replacement** (`SMART_WEAR`, WARNING, from `SMART_WEAR_WARN_PCT`) | Wear is getting high. | Order a replacement; the forecast says roughly when. |
| **could not read SMART** (`SMART_READ_FAILED`, WARNING) | The dock's bridge did not pass the SMART commands, or `smartctl` did not answer. (A helper that is only busy with another drive is not a failure: the reading is simply tried again 15 minutes later.) | Usually harmless; the next reading tries again. If it never works: `sudo smartctl -x -d sat /dev/sdX` on headset shows why. |
| *SMART not reported* (grey) | The SSD or bridge reports no SMART data. | Nothing to do; 321Backup's own checksums still protect the copies. |

**Life forecast.** Shown on the drive page once readings span 7 days: the years until
wear reaches 100 % and until the rated endurance (TBW, 300 TB for the Samsung 870 EVO
500GB; `SMART_RATED_TBW` for other models) is used, whichever comes first. With one
nightly copy, expect decades. A single 1 % step in wear early on is not extrapolated
(the data-written estimate is used until wear has risen 2 % or over 90 days). When a
drive is pointed at another SSD (a clone accepted on the dashboard), its history starts
again.

**Self-test.** **Run short self-test** on the drive page makes the SSD check itself for
about 2 minutes. It reads its own flash, changes nothing and does not stop backups; it is
refused while a job is queued or running on the drive. The result appears under *Last
self-test* about 3 minutes later. Pulling the drive meanwhile only cancels the test.

**History.** Every reading is kept for 30 days, then one per drive per day for two
years, then one per month; the full report of a reading is kept for 30 days.

## Status readout over SSH

A read-only status board in any terminal, for a spare screen next to the dock or a quick
look from a laptop:

```bash
ssh -p 5322 status@headset          # any user name, no password; "ascii@" = plain ASCII boxes
```

It shows the dock as four bay boxes (2×2, numbered by the hub port / LUN in the bay's
USB name, or else by the remembered bay names in sorted order; an empty bay keeps its
place) with **SAFE TO REMOVE** / **DO NOT REMOVE**, what each drive is doing (with a
progress bar while copying), its newest night, free space, SMART summary and last error,
**TAKE THIS ONE** on the drive *Which drive do I take?* picks, and a blinking marker
while Identify blinks a bay. On the right: the alerts and the event log, newest first.
The top bar has HEALTH (OK / WARN / DOWN, the same as the dashboard and Kuma), the next
copy and verify, a refresh hold, and the clock; the bottom line has the keys and the
off-site drives. Keys: `q` quit, `p` pause the log (the bays and alerts stay live; it
resumes by itself after a minute), `w` wrap long log lines.

| Symptom | What to do |
|---|---|
| `Connection refused` | The readout is off (`TERMINAL_SSH_PORT=0`), the port is blocked by the firewall, or it could not start: the yellow banner "status readout over SSH is off" says why; look for `TERMINAL_LISTEN_FAILED` in the event feed / `journalctl -u 321backup` ("cannot listen on 0.0.0.0:5322: Address already in use"). A taken port is tried again for 2 minutes, then every 5 minutes by the watchdog. If another program holds it, change `TERMINAL_SSH_PORT` in `.env` and restart. The rest of 321Backup runs normally either way. |
| `Connection closed` right after connecting | More than 4 connections from your address are open (close some), or the login took longer than 10 seconds. |
| Disconnected with "Too much input" | The client sent a lot of keys or window resizes at once (e.g. a paste). Reconnect. |
| ssh warns that the host key **changed** | `data/ssh_host_key` was deleted or the app folder was replaced, so a new key was made. Check the fingerprint on headset (`ssh-keygen -lf ~/321Backup/data/ssh_host_key`, also in the service log at start), then `ssh-keygen -R "[headset]:5322"` on your computer. |
| Boxes are drawn with odd characters | The client is not in UTF-8 (PuTTY: Window → Translation → UTF-8), or connect as `ascii@headset`, or set Settings → Status readout → *Plain ASCII boxes*. |
| "make the window bigger" | The window is smaller than 40×10. 120×34 or more shows the full layout; smaller windows get a one-column list. |
| "too many viewers" | `TERMINAL_MAX_SESSIONS` (8) are connected. Close one, or raise it in `.env`. |
| The log does not move | `LOG PAUSED` in the top bar: press `p` (it also resumes by itself after a minute). The bays stay live while the log is paused. |
| Bay numbers do not match the physical bays | The numbers come from the USB names (see the README). Note which number each physical bay shows once; if the dock's bays are not ports 1–4 of one hub, the order is the sorted bay names. |
| `ssh … status@headset somecommand` prints one screen and exits | By design: commands are never run; you get a plain-text snapshot. |

Each viewer that connects or leaves is logged (`TERMINAL_CONNECT` / `TERMINAL_DISCONNECT`,
INFO, with the client address; in the event feed at most once a minute per client, in
syslog every time).

## Uptime Kuma

The monitor shows the same health as the dashboard. A **DOWN** message names its
reason(s). The most common ones, and what clears them:

| Message | Clears when |
|---|---|
| `newest source night … refresh failed` / `invalid` | The next 02:00 run succeeds (see `/var/log/pg-refresh.log`). |
| `No heartbeat in the time window` (Kuma's own message) | The next push arrives. If it keeps coming back: set Kuma's heartbeat interval to at least twice `KUMA_HEARTBEAT_MINUTES`, look for a *Pending* entry just before it in Kuma (with retries set, Kuma 2 shows the app's real reason only there), and for `kuma push to … failed` in `journalctl -u 321backup`. |
| `today's 02:00 refresh did not run` / `failed` / `started but never finished` | Today's refresh log shows a clean run (checked from 03:15; not reported while the refresh is held on purpose). |
| `last daily sync failed (Blue-1)` / `last sync failed (Blue-1)` | That drive syncs fine again: plug it back in, or press **Sync**. Insert and manual syncs count too. |
| `Blue-1 removed too early` | Blue-1 is back in the dock and its repair job has finished. |
| `Blue-1 filesystem needs repair` | **Check & repair filesystem** reports clean (see [Recovering a damaged drive](#recovering-a-damaged-drive)). |
| `two copies of Blue-1 in the dock` / `identity conflict on …` | The copy is removed, or the conflict is confirmed on the dashboard. |
| `job #N running for over 6 h` | The job ends (cancel it on its page, or restart 321backup). `JOB_STUCK_HOURS` sets the limit. |
| `job runner error` / `scheduler problem` | The watchdog restarted it, or after `sudo systemctl restart 321backup`. |
| `daily sync has not run since …` | The next daily sync runs (it also runs shortly after a restart if 03:30 was missed). |
| `refresh hold set for N h` | The hold is released on the dashboard. |
| `hold flag path not in the refresh script` | `HOLD_FLAG_PATH` in `.env` and `HOLD=` in the patched script name the same file (docs/SCRIPT_PATCH.md). |
| `corrupt copy: Blue-1 2026-11-30` | A sync replaces the copy (while headset still has the night), or 7 days after it was found if it cannot be replaced. |
| `last scrub failed (Blue-1)` | A later sync or scrub of that drive succeeds. |
| `last verify restore failed` | The next verify restore passes (run one from the **Verify** page). A table restored empty while the test copy has rows, or a dump without table data, fails it. |
| `no drive received a night for N h` | An SSD is docked and synced. |
| `Blue-1 SSD failing (SMART)` / `Blue-1 SMART error` | A later SMART reading of Blue-1 shows no error (rarely happens: replace the drive, then **Forget** the old one). See [Drive health (SMART)](#drive-health-smart). |

## ntfy (critical alerts on a phone)

Syslog gets every step; the ntfy topic (**Settings → ntfy**) gets only what needs a person:
every Kuma DOWN reason in the table above (a failed sync — a write or read error, a full
drive —, a corrupt copy, a failing SSD, a drive removed too early, a stuck job...), plus:

| Message | Means / clears when |
|---|---|
| `Blue-1 away for 15 days` | Blue-1 has not been in the dock for `DRIVE_AWAY_WARN_DAYS`. Clears when it is back. |
| `off-site copy 9 days old` / `no drive off-site` / `no good copy off-site` | The drives are not being rotated: the newest night on any drive away from the dock is older than `OFFSITE_WARN_DAYS` (7), or every drive has been in the dock that long. Clears when an up-to-date drive is taken off-site (**Which drive do I take?**). |
| `Blue-1 sync retries used up` | Automatic retries stopped; check the last sync job, then **Sync now**. |
| `321Backup error: …` | A one-off failure (a restore that could not be rolled back, an unmount that failed, a lost job, a watchdog restart...). Sent at once; see the event feed. |

A problem is sent once it has lasted a minute, again every `NTFY_REPEAT_HOURS` (24) as
"Still: …", and "Resolved: …" follows when it is gone. Press **Send Test** after saving
the topic. On the public ntfy.sh the topic name is the password: make it long and random,
or use a protected topic with an access token.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Every night shows log **unknown** and nothing is copied | The service user cannot read `/var/log/pg-refresh.log` (or `REFRESH_LOG` in `.env` is wrong) | Re-run `sudo ./install.sh` in the app folder: it checks and grants read access (`setfacl -m u:<user>:r`). If logrotate re-creates the file, the ACL can be lost: use `create 0644` there, or re-run install.sh. |
| No nights at all on the Nights page | The service user cannot read `/home/pgbackups`, or `SOURCE_ROOT` is wrong | Re-run `sudo ./install.sh`, or by hand: `sudo setfacl -R -m u:<user>:rX /home/pgbackups && sudo setfacl -R -d -m u:<user>:rX /home/pgbackups` |
| A night is **invalid**: `SHA256SUMS: extra: …` | The refresh script wrote a file after its checksum step, or hashes only some files | Make the checksum step hash every file and run last (docs/SCRIPT_PATCH.md §2). |
| A night is **invalid**: `pg_restore -l failed` / `unreadable` | The dump is truncated (disk full during `pg_dump`, killed job) | Check the refresh log and free space on headset. That night cannot be copied; the next good night will be. |
| Sync fails: `newest night … does not fit` | The SSD is too small for one night plus the 10% reserve | Use a bigger SSD, or lower **Free-space reserve** carefully. |
| Sync log: `pruning is paused …` | An earlier copy to this drive failed verification | Check the drive, cable and dock bay (move it to another bay), then run **Sync** by hand. |
| Sync fails: `could not remount … the copy is discarded` | Something keeps the drive's filesystem busy (a shell `cd`'d into `/mnt/321backup/…`, an indexer) | `sudo fuser -vm /mnt/321backup/*` to find it, close it, run **Sync** again. |
| Sync waits, then fails: `still being read by the backup explorer` | A long CSV export from that drive was still streaming | Let the export finish (or close its tab), then sync again. |
| Drive shows **unrecognized** | A `321B-*` filesystem without a readable marker (a damaged marker or an interrupted initialize) | There is no repair button for it (only registered drives have one). If it may hold nights you need, check it by hand ([Recovering a damaged drive](#recovering-a-damaged-drive), steps 1 to 3, and step 5 to copy nights off). Only if it is expendable: **Initialize…** with the serial confirmation. |
| A registered drive fails every sync with `marker missing or unreadable` | Its marker file was damaged | Run **Check & repair filesystem**. If the marker is still unreadable, copy off the nights you need (step 5 below), then **Forget** the drive and initialize it again. |
| Drive shows **unregistered** / `DRIVE_ADOPTABLE` | A drive from another 321Backup install, or this app's database was replaced | **Adopt…** it if you want its nights kept and used, or erase it. |
| **DRIVE_DUPLICATE** / **duplicate** in the dock | A byte-for-byte clone of a docked drive | Remove the clone, or re-initialize it once the original is out of the dock. |
| **DRIVE_IDENTITY_CONFLICT** | A device carries a registered drive's marker but another filesystem or serial | Remove it; or, if it is that drive restored onto a new SSD, confirm it on the dashboard. |
| A disk is ignored: **not on the pinned dock** | The pin in `/etc/321backup/helper.conf` does not match it (moved the dock to another USB port?) | Fix the pin as root (`ls -l /dev/disk/by-path`), then `sudo systemctl restart 321backup`. |
| A setting cannot be saved: *can only be changed in …/.env* | Paths, programs, drive filters and the local PostgreSQL connection are not editable over the web | Edit `.env` in the app folder (e.g. `~/321Backup/.env`), then `sudo systemctl restart 321backup`. |
| Banner: *settings moved to .env* | An older version stored those settings in the database | Copy the values into `.env`, restart. |
| Mount errors / `sudo: a password is required` | Helper or sudoers not installed (or installed for another user), or the unit has `NoNewPrivileges` | Re-run `sudo ./install.sh` from the app folder as the service user; do not add sandboxing options to the unit. |
| Verify / restore fails: `Peer authentication failed` or `role … does not exist` for the service user | `LOCAL_PG_USER` in `.env` is not the service user's name, or the role is missing | Set `LOCAL_PG_USER=<user>` in `.env`, re-run `sudo ./install.sh` (it creates the role), restart. |
| Weekly verify **skipped**: `no SSD in the dock` | No SSD was docked on Sunday at 23:00 | Dock a synced SSD and press **Run verify restore now** on the Verify page. |
| Weekly verify **skipped**: `newest night … h old` | The docked SSD has not received last night's dump | Sync it first, then run the verify. |
| Verify / replace restore refused near 02:00 | Restores never overlap the 02:00 refresh (01:45 until its `=== refresh done`) | Wait until the refresh is done, or use *suffix* mode. |
| Verify **failed**: `role … does not exist` | `globals.sql` was not applied and a role is missing locally | The verify applies globals when needed; check the log for the first error. |
| Restore fails: `LOCAL_PG_HOST … is not local` | The setting points at another server | Restores only ever go to the local cluster: empty (socket), a socket folder, or localhost. |
| Hold cannot be set or released: `does not look like a hold flag` | `HOLD_FLAG_PATH` (in `.env`) points at an existing file that is not a hold flag | Point it back at `/var/lib/321backup/hold-refresh`. 321Backup never overwrites or deletes other files. |
| Pages return `Untrusted Host header` | The browser uses a name or IP address that is not in `TRUSTED_HOSTS` | Add it to `TRUSTED_HOSTS` in `.env`, then `sudo systemctl restart 321backup`. |
| Service keeps restarting, then `start request repeated too quickly` | A start-up error (bad `.env` line, `data/` not writable, missing `SECRET_KEY`) | `journalctl -u 321backup -n 200`, fix it, then `sudo systemctl reset-failed 321backup && sudo systemctl start 321backup`. |
| Kuma never changes | Wrong push URL (Settings → Uptime Kuma), or Kuma unreachable from headset | **Settings → Uptime Kuma → Test** shows the HTTP status or connection error. |
| No ntfy messages | Wrong topic URL or token, or the server unreachable from headset | **Settings → ntfy → Send Test** shows the HTTP status or connection error; while sends fail the banner says *ntfy unreachable* and they are retried every minute. Subscribe to the same topic in the ntfy app. |
| Nothing in syslog | Wrong host, port or protocol, or a firewall | **Settings → Syslog → Test**; try `rfc3164` if the lines arrive garbled. While the server cannot be reached the banner says *syslog unreachable*; lines are queued (up to 2000) and then dropped, never blocking a job. |
| Banner *invalid settings in .env* | A `.env` value with a comment on the same line (systemd keeps it as part of the value) | Put the comment on its own line, restart. |
| Banner *full-read verify is off* | `FULL_READ_VERIFY=false` in `.env` | Remove it (or set `true`) unless you are testing, restart. |
| Every night **unknown** after a log rotation | logrotate re-created `/var/log/pg-refresh.log` without the ACL | Re-run `sudo ./install.sh`; it prints the line to add to the logrotate rule (`create 0644 root root` or a `postrotate` `setfacl`). |
| **Identify** says the drive is busy | A job is using or waiting for that drive, or it is mounted | Wait for the job; the light is already flickering with the copy. |
| **Identify** says *try again in a minute* | Another drive operation (mount, filesystem check, initialize) holds the helper lock | Wait for it to finish and press Identify again. |
| **Identify** shows no blinking light | The helper refused the disk (not USB, not on the pinned dock: the error is shown at once), the blink ended early (yellow bar on the dashboard), or the on/off times do not suit the dock's light | Try `sudo /usr/local/sbin/321backup-helper identify /dev/sdX 20 1500 1000` by hand and raise `IDENTIFY_ON_MS`. |
| Jobs stuck in **queued** after a restart | Not possible: jobs left over from a previous run are marked failed at start-up (`JOB_INTERRUPTED`) | Drives in the dock are repaired and synced automatically; start other jobs again. |
| `HOLD_LEFT_SET` / `HOLD_STILL_SET` at start-up | The 02:00 refresh hold is still set (a restore that set it was interrupted) | Finish the recovery, then **Release hold** on the dashboard. It is never released automatically. |

## Service management

321Backup runs as the user who installed it, from the git checkout in that user's home
(below `~/321Backup`), as the systemd service `321backup`.

```bash
systemctl status 321backup
journalctl -u 321backup -f                      # app log
journalctl -t 321backup-helper                  # privileged probe/mount/umount/fsck/init actions
sudo systemctl restart 321backup                # after editing .env or /etc/321backup/helper.conf
```

| What | Where |
|---|---|
| Code, venv, configuration | `~/321Backup/`, `~/321Backup/venv/`, `~/321Backup/.env` (mode 0600) |
| App database | `~/321Backup/data/321backup.db` (unless `DATABASE_URL` is set) |
| Hold flag | `/var/lib/321backup/hold-refresh` (folder owned by the service user) |
| Drive mounts | `/mnt/321backup/<filesystem uuid>` (root-owned; only while a job uses the drive) |
| Helper, dock pin, install id | `/usr/local/sbin/321backup-helper`, `/etc/321backup/helper.conf`, `/etc/321backup/install-id` |
| sudoers rule, unit | `/etc/sudoers.d/321backup`, `/etc/systemd/system/321backup.service` |

### Install, upgrade, uninstall

```bash
git clone <repo-url> ~/321Backup && cd ~/321Backup && sudo ./install.sh   # install
cd ~/321Backup && git pull && sudo systemctl restart 321backup          # upgrade (+ sudo ./install.sh when the CHANGELOG says so)
cd ~/321Backup && sudo ./install.sh --uninstall                           # remove
```

`install.sh` is safe to run again: it re-installs the requirements, helper, sudoers rule
and unit, re-checks read access to the dumps and the refresh log, never overwrites
`.env`, and restarts the service. It refuses while a 321Backup job is running or queued
(a restart would cut a restore in half; wait, or add `--force`), removes group/other write
permission in the app folder (a umask 002 checkout) and gives root-owned leftovers back
to the service user, refuses `install.sh` or `deploy/` files that differ from the git
checkout, and shows
the difference and asks before it replaces the installed helper, sudoers rule or
02:00 refresh script `/usr/local/bin/refresh-test-db.sh` (`--yes` answers yes when there
is no terminal; `--skip-refresh-script` leaves the refresh script alone). The refresh
script is never replaced while it is running, and the previous one is kept as
`refresh-test-db.sh.pre-321backup`. It also warns when a logrotate rule would
re-create `/var/log/pg-refresh.log` without the read ACL, and prints what to add. `--uninstall` stops the service, unmounts
any drive still mounted and removes the unit, helper and sudoers rule; it keeps the app
folder, `.env`, the database, `/etc/321backup`, the PostgreSQL role and every SSD. See
the [README](../README.md#install) for each step and for moving from an older
`/opt/321Backup` install.

### App database

It holds settings and history only. Back it up with
`sqlite3 ~/321Backup/data/321backup.db ".backup /somewhere/321backup.db"` (or copy it
while the service is stopped). Losing it loses no backups: every SSD carries its own
manifests, and a drive this installation initialized is registered again when it is
plugged in (its marker carries `/etc/321backup/install-id`; keep that file). Drives
from another installation must be adopted on the dashboard.

After such a loss the nights on the SSDs are *adopted* (found on the drive, not copied
by this database). A night headset still has is checked against headset's checksums and
restores normally. A night headset no longer has cannot be checked against anything,
so restoring it asks you to type the drive's name, and its `globals.sql` is not applied
(create missing roles by hand). This is deliberate: an SSD that was out of the building
could carry a forged night.

Housekeeping: events beyond the newest 5000 and log lines of jobs that finished more
than 180 days ago are deleted daily at 04:10. Job rows themselves are kept. Rows of
source nights whose folder is gone are kept too (one small row per day), because their
checksums are what drive copies of those nights are checked against.
