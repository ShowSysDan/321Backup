# 321Backup

321Backup copies the nightly PostgreSQL dumps on **headset** onto grab-and-go SSDs,
proves every copy can be read back, and restores them into headset's local PostgreSQL
when you need them.

## What it does

**The 3-2-1 idea.** Keep 3 copies of your data, on 2 different kinds of storage, with
1 copy somewhere else. The live databases and headset's dump folder are the first
copies. 321Backup makes the off-site one: an SSD that someone takes home at the end of
the day.

**The nightly flow.**

| Time (headset local) | What happens |
|---|---|
| 02:00 | `/usr/local/bin/refresh-test-db.sh` (root, cron) writes `/home/pgbackups/YYYY-MM-DD/` (`globals.sql` plus one `pg_dump -Fc` file per database), logs to `/var/log/pg-refresh.log` and rebuilds the local test databases from the dumps. |
| 03:30 | **Daily sync.** 321Backup checks that the 02:00 run finished cleanly, checks the new night's files, and copies every good night that is missing onto every 321Backup SSD in the dock, newest first. |
| any time | **Drive inserted.** 30 seconds after an SSD is plugged in, it gets the same sync, so a drive coming back from off-site catches up at once. |
| Sunday 23:00 | **Verify restore.** The newest copy on a docked SSD is restored into the local PostgreSQL and compared with the test databases. |

**Grab-and-go drives.** The Blackmagic 4-bay USB SSD dock holds up to four SSDs. Each
SSD is its own ext4 disk with complete, self-contained nights on it. Drives are only
mounted while a job is using them, so at the end of the day someone can pull any drive
the dashboard shows as **safe to remove** and take it home. No eject step is needed.

**What else it does.**

* Fills each SSD with as many nights as fit and keeps 10% free. When space runs out it
  deletes the **oldest** nights first, and never deletes a night to make room for an
  older one.
* Checks every copy several times (see [Verification levels](#verification-levels)),
  and re-reads every drive every 30 days to catch SSDs that go bad on the shelf.
* Watches each SSD's own health report (SMART): warns when an SSD starts to wear out or
  fail, and estimates how many years it has left.
* Reports each step to syslog and the overall health to Uptime Kuma.
* Restores any night, from headset or from an SSD, into headset's **local** PostgreSQL.
  It never connects to the production server.
* Lets you look inside a dump (schemas, tables, rows as CSV) without restoring it.

The app keeps its own state in SQLite, never in the PostgreSQL it backs up, so it keeps
working while the test cluster is broken or being rebuilt.

---

## Contents

* [Requirements](#requirements)
* [Install](#install)
* [Service management](#service-management)
* [First-time setup](#first-time-setup)
* [Preparing SSDs](#preparing-ssds)
* [Daily operation](#daily-operation)
* [Finding a drive: Identify and Which drive do I take?](#finding-a-drive-identify-and-which-drive-do-i-take)
* [Drive health (SMART)](#drive-health-smart)
* [Encryption and keys](#encryption-and-keys)
* [Status readout over SSH](#status-readout-over-ssh)
* [Patch the 02:00 refresh script](#patch-the-0200-refresh-script)
* [Weekly verify restore](#weekly-verify-restore)
* [Recovery restore](#recovery-restore)
* [Inspecting dumps without PostgreSQL](#inspecting-dumps-without-postgresql)
* [Alerts: syslog and Uptime Kuma](#alerts-syslog-and-uptime-kuma)
* [Troubleshooting](#troubleshooting)
* [Upgrading](#upgrading)
* [Uninstalling](#uninstalling)
* [Security notes](#security-notes)
* [Settings reference](#settings-reference)
* [Verification levels](#verification-levels)
* [How it is built](#how-it-is-built)
* [Development and tests](#development-and-tests)

---

## Requirements

* Debian/Ubuntu on headset (headset runs Debian 13 "trixie", kernel 6.12, Python 3.13),
  with `sudo` rights for your account.
* Python 3.10 or newer with `python3-venv`.
* `util-linux`, `e2fsprogs` (`mkfs.ext4`, `e2fsck`, `debugfs`), `gdisk` (or `parted`),
  `udev`, `smartmontools` 7.x (`smartctl`, for [drive health](#drive-health-smart)), and
  `cryptsetup-bin` 2.4 or newer (for [encrypted drives](#encryption-and-keys); Debian 13
  ships 2.7). `acl` (`setfacl`) is recommended: `install.sh` uses it to give you read access
  to the dumps.
* PostgreSQL 17 with the local test cluster (client programs in
  `/usr/lib/postgresql/17/bin`), and peer authentication for local socket connections
  (`local all all peer` in `pg_hba.conf`, the Debian/Ubuntu default).
* The 02:00 `refresh-test-db.sh` writing `/home/pgbackups/` and `/var/log/pg-refresh.log`.
* The Blackmagic dock on a USB port, and one or more SSDs for it.

```bash
sudo apt install python3 python3-venv sudo util-linux e2fsprogs gdisk udev smartmontools cryptsetup-bin acl git
```

---

## Install

321Backup runs from a git checkout in your home folder, as **your** user (there is no
separate service account).

```bash
cd ~
git clone <repo-url> 321Backup
cd ~/321Backup
sudo ./install.sh
```

`install.sh` must be run with `sudo` from your own account: the service then runs as
`$SUDO_USER`. To run it as another existing user, clone the repository as that user
and use `sudo ./install.sh --user NAME`. Running it again is safe; it is also how you
upgrade.

What it does, step by step:

1. Checks the tools listed under [Requirements](#requirements).
2. Creates the folders:
   * `~/321Backup/data/`: the app database `321backup.db` (SQLite);
   * `/var/lib/321backup/`, owned by you, mode 0755: the 02:00 refresh **hold flag**
     `hold-refresh`. It is outside your home folder so the refresh script finds it at a
     fixed path;
   * `/mnt/321backup/`, owned by root: where drives are mounted while a job uses them.
3. Creates `~/321Backup/venv/` as you and installs `requirements.txt` into it.
4. Creates `~/321Backup/.env` from `.env.example` if there is none, with a random
   `SECRET_KEY`, `LOCAL_PG_USER` set to your user name, and `TRUSTED_HOSTS` set to this
   machine's names and IP addresses. An existing `.env` is never overwritten; if it has
   no `SECRET_KEY` or no `LOCAL_PG_USER`, those lines are appended. `.env` is set to
   mode 0600, owned by you.
5. Installs the privileged helper `deploy/321backup-helper` as
   `/usr/local/sbin/321backup-helper` (root:root 0755). It does the few things that need
   root: read a drive's marker, mount, unmount, check (`e2fsck -p`), initialize, and
   blink a bay's light by reading from its SSD (identify, read-only). It
   validates every argument and only touches USB disks. It also creates
   `/etc/321backup/helper.conf` (the dock pin, empty at first) and
   `/etc/321backup/install-id` (written into every drive this installation initializes).
6. Installs `/etc/sudoers.d/321backup` (root:root 0440, checked with `visudo -cf`): you
   may run that one helper as root without a password, and nothing else.
7. Creates a PostgreSQL role with your user name (`LOGIN SUPERUSER`, peer authentication
   over the Unix socket). Restores drop and create databases, apply `globals.sql`
   (roles) and restore objects owned by other roles, which needs a superuser on the
   local test cluster. An existing role is left as it is; you get a warning if it is not
   a superuser.
8. Checks that you can read `/home/pgbackups` and `/var/log/pg-refresh.log`. If not, and
   `setfacl` is installed, it grants you read access with an ACL
   (`setfacl -R -m u:<you>:rX` plus a default ACL, so the night folders the script
   creates later are readable too). ACLs add access for one user without changing
   owners or modes. If logrotate or the script re-creates the log file, the ACL can be
   lost: run `sudo ./install.sh` again to re-check, or have the script create the log
   with mode 0644.
9. Installs the 02:00 refresh script `deploy/refresh-test-db.sh` as
   `/usr/local/bin/refresh-test-db.sh` (root:root 0755). It is the documented
   2026-09-28 script plus the two 321Backup additions (see
   [Patch the 02:00 refresh script](#patch-the-0200-refresh-script)), with `HOLD=` set
   to `HOLD_FLAG_PATH` from `.env`. If the installed script is different, the installer
   shows the diff (any local edits you made show up there) and asks first (`--yes` answers
   yes), and keeps the old one as `/usr/local/bin/refresh-test-db.sh.pre-321backup`. It
   refuses while the refresh is running. `--skip-refresh-script` leaves the installed
   script alone. It also checks that `/etc/cron.d/pg-refresh` runs it.
10. Writes `/etc/systemd/system/321backup.service` from `deploy/321backup.service`,
   enables it, (re)starts it and prints the address of the web page.

The unit it writes looks like this (for user `alice`):

```ini
[Service]
User=alice
Group=alice
WorkingDirectory=/home/alice/321Backup
EnvironmentFile=/home/alice/321Backup/.env
ExecStart=/home/alice/321Backup/venv/bin/gunicorn --workers 1 --worker-class gthread --threads 8 --timeout 120 --graceful-timeout 60 --bind 0.0.0.0:5321 --access-logfile - 'app:create_app("production")'
Restart=always
```

`--workers 1` is required: the scheduler and the job queue live in that one process.
Options: `--no-start` installs without starting; `--uninstall` see
[Uninstalling](#uninstalling).

---

## Service management

```bash
systemctl status 321backup
sudo systemctl restart 321backup         # after editing .env or /etc/321backup/helper.conf
sudo systemctl stop 321backup
journalctl -u 321backup -f               # app log, live (add sudo if you are not in the adm group)
journalctl -u 321backup --since today
journalctl -t 321backup-helper           # every privileged probe/mount/umount/fsck/init
```

The service restarts by itself within 5 seconds if it crashes (`Restart=always`). On
start-up it marks interrupted jobs as failed, unmounts drives left mounted, and
re-checks every docked drive.

The web page is at `http://headset:5321/` (or headset's IP address).

---

## First-time setup

1. **Settings that live in `.env`.** Folders, programs, the drive filters and the local
   PostgreSQL connection can only be set in `~/321Backup/.env` (then
   `sudo systemctl restart 321backup`; see [Security notes](#security-notes)). They are
   listed in `.env.example` and under [Settings reference](#settings-reference); the
   defaults suit headset.
2. **Settings page.** Open `http://headset:5321/settings`:
   * **Syslog**: host and port (default `10.201.2.102:514`), protocol (udp/tcp), facility, tag and format (`rfc5424`, or
     `rfc3164` if lines arrive garbled). Press **Send Test**.
   * **Uptime Kuma**: the push URL, heartbeat interval and stale limit. Press **Send Test Push**; the
     Kuma monitor should turn green.
   * **ntfy** (optional): the topic URL (and an access token for a protected topic) for
     critical alerts on a phone. Press **Send Test**.
   * **Schedule**: daily sync time (03:30), sync on insert, scrub interval (30 days).
   * **Verify Restore**: day and time (Sunday 23:00), mode (`sidebyside` or `replace`),
     maximum backup age, size tolerance.
3. **Pin the dock** (recommended). As root, put the dock's USB port or USB id into
   `/etc/321backup/helper.conf`; the comments in that file explain each option. Then
   `sudo systemctl restart 321backup`. From then on any USB disk that is not in the dock
   is ignored.
4. **Patch the refresh script** (recommended): see
   [Patch the 02:00 refresh script](#patch-the-0200-refresh-script).
5. **Initialize the SSDs**: see [Preparing SSDs](#preparing-ssds).

---

## Preparing SSDs

Put a new SSD in the dock. The dashboard's dock panel shows it as **Blank drive**.

1. Click **Initialize…**.
2. Give it a name of 1–12 letters, digits, `-` or `_` (for example `Blue-1`), and type
   the name again to confirm. Write the same name on the drive's label.
3. The job creates a GPT partition table, one ext4 partition labelled `321B-<name>`,
   and a marker file `/.321backup/drive.json` holding the drive's name, its filesystem
   UUID and this installation's id. Press **Sync now** on the drive's page to fill it
   straight away, or leave it for the 03:30 sync.

A disk that already holds data shows as **Foreign drive**. To erase it you must also
type its serial number (or device path), so you cannot erase the wrong disk by accident.
Just before it erases anything the job checks again that it is the same disk (serial,
size, path); the helper checks the serial and size once more as root.

**Why random USB drives are ignored.** 321Backup only mounts, syncs, checks or prunes
drives it initialized itself (or that you adopted), and only when both the filesystem
UUID and the marker match what it recorded. A USB stick someone plugs into headset, a
drive from another 321Backup installation, or a byte-for-byte clone of a drive is only
listed, never written to:

| Dock panel shows | Meaning | What to do |
|---|---|---|
| a drive name | A registered 321Backup drive. | Nothing. |
| **Blank drive** | No filesystem, no partitions. | **Initialize…** to use it. |
| **Foreign drive** | Holds other data. | Leave it, or **Initialize…** with its serial to erase it. |
| **Unrecognized 321Backup drive** | `321B-*` label but no readable marker. | If it may be one of yours, do **not** initialize it: check its filesystem by hand first ([docs/OPERATIONS.md](docs/OPERATIONS.md#recovering-a-damaged-drive), steps 1 to 3) and copy off any night you need. Only if it is expendable: **Initialize…** with its serial. (Only registered drives have a repair button.) |
| **Unregistered 321Backup drive** | A valid 321Backup drive this installation does not know. | **Adopt…** (type the name twice) to use it with its nights. |
| **Identity conflict** | Carries a registered drive's marker but is a different disk. | Remove it, or if it really is that drive (restored onto a new SSD), **This is Blue-1…** and type the name. |
| **Duplicate drive** | Two devices carry the same filesystem. Neither is used. | Remove one. |
| **Not on the pinned dock** | Does not match `/etc/321backup/helper.conf`. | Nothing; or change the pin as root. |

A drive this installation initialized is registered again automatically if the app
database is lost (WARNING `DRIVE_ADOPTED`), because its marker carries
`/etc/321backup/install-id`. Keep that file.

Retiring a drive: unplug it, then **Forget** on its page. Only its records are removed.

---

## Daily operation

The normal day needs no clicks. Check the **dashboard** once a day: the health line,
the **Last 02:00 refresh** tile, the last sync of each drive and the event feed. Every
job's full log is under **Jobs**.

**Safe to remove** means the drive is not mounted and no job is using it or waiting for
it. You can pull it at any time. A drive marked **busy** is being synced, checked or
restored from: wait, or cancel the job on its page. **Eject** unmounts a drive that was
left mounted.

**Grab-and-go.** At the end of the day press **Which drive do I take?** on the dashboard:
it names the drive and its bay and makes that bay's light blink slowly, about once a
second (a drive that is copying flickers fast instead). Pull that SSD and take it off-site. Bring back the drive that was away and plug it in: 30 s later it is
synced with every night it missed that headset still has. See
[Finding a drive](#finding-a-drive-identify-and-which-drive-do-i-take).

Pulling a drive that is in use is reported loudly (red banner on every page, ERROR
`DRIVE_REMOVED_UNSAFELY` in syslog, Kuma DOWN). Put it back and it is checked and
repaired automatically; see [Troubleshooting](#troubleshooting).

Jobs run **one at a time**. A job queued behind a long copy is waiting, not stuck.

**Where each drive has been.** Every insert and removal is recorded. The event says how
long the drive was away or in the dock (`DRIVE_INSERTED drive=Blue-1 away_s=281520 Blue-1
inserted (bay 2) after 3 days 6 hours away`). The **Drives** page shows how long each drive
has been out, and marks a drive **not seen in a while** once it has been away longer than
`DRIVE_AWAY_WARN_DAYS` (14; one WARNING `DRIVE_AWAY_LONG` per absence). Each drive's page
has its **track record**: syncs and file checks, verify restores (test), recovery drills
(suffix restores, nothing replaced) and real recoveries (replace restores) it was the
source of, its failed jobs, and an **In and out of the dock** table.

**Unfinished syncs are retried.** A sync that ends `partial` or `failed` (a copy or verify
failed, a night changed on headset, the drive could not be mounted) is tried again
automatically after 2, 4, 8, … minutes (at most 60 between tries) until the drive is up
to date, up to `SYNC_RETRY_MAX` (10) times in a row. Syslog gets WARNING
`SYNC_RETRY_SCHEDULED` for each retry, INFO `SYNC_RECOVERED` when it catches up and ERROR
`SYNC_RETRY_GAVE_UP` (plus a banner) when it stops trying. The next daily sync, a
re-insert or **Sync now** starts a new round. A night that simply does not fit is not
retried: that needs more room, not another try.

More detail (status meanings, Kuma messages, manual repairs):
[docs/OPERATIONS.md](docs/OPERATIONS.md).

---

## Finding a drive: Identify and Which drive do I take?

The dock has four identical bays, and the dock gives the computer no way to switch its
lights on or off. But a bay's activity light comes on whenever its SSD is read. So to
show you a bay, 321Backup **reads** from that SSD in a slow rhythm: about 1 second of
continuous reading (light on), then 1 second with no reading (light off), for 30 seconds.
It only ever reads; nothing on the SSD is written or changed.

**Identify.** Every drive card on the dashboard, every drive on the **Drives** page and
each drive's own page has an **Identify** button (light bulb). So do the blank and
foreign SSDs in the dock panel, so you can find the blank SSD before you initialize it.
While a bay blinks, the dashboard, the Drives page and the drive's page show a blue
*Blinking* bar with **Stop blinking**, and the bay's card shows *blinking*. If a blink
ends early (for example the SSD could not be read), the bar turns yellow and says why.

* Only one bay blinks at a time: pressing Identify on another drive stops the first.
* It never gets in the way of a backup. A drive that is copying, waiting for a job, or
  mounted is not blinked ("Blue-1 is copying right now — its light is already busy").
  A blink stops by itself when a job starts on or mounts that drive, when the drive is
  pulled out, and when 321Backup stops. The helper also checks before every "on" phase
  that the SSD is still the same one and that nothing on it is mounted.
* If another drive operation (a mount, a filesystem check, an initialize) is running,
  Identify answers "try again in a minute" instead of waiting.
* Pressing Identify again within 2 seconds is answered "try again in a few seconds".

**Which drive do I take?** The button at the top of the dashboard picks the drive to take
off-site now, shows its name and bay in large letters, and starts the slow blink on that
bay. Take that SSD; nothing needs to be ejected. It picks among the registered drives in
the dock that are safe to remove right now and healthy (no job on them, not mounted, no
repair or filesystem problem pending, last sync not failed, pruning not paused, newest
copy good):

1. a drive that holds headset's newest valid night (up to date) comes first;
2. among those, the drive that has been in the dock the **longest**, so drives take
   turns and the one that just came back stays to receive tonight's copy.

If a drive that holds the newest night is only busy for now (copying, being verified,
mounted, or plugged in less than a minute ago so its copy is about to start), it says to
**wait for that drive** and does not start a blink; the best other drive is shown with a
**Blink … anyway** button in case you cannot wait. If no drive is up to date, it offers
the best older one with a warning (press **Sync now** first if you can wait). If no
drive qualifies it says why for each one, for example *Blue-1: copying now* or *Red-2:
newest night 2026-11-30 is older than headset's 2026-12-01 — a copy is queued*. If no
other drive in the dock could take tonight's copy (it is the only one, or the others
need a repair), it warns that taking it leaves nothing to copy tonight.

**Tuning the blink.** Settings → Drives: `IDENTIFY_SECONDS` (30), `IDENTIFY_ON_MS`
(500) and `IDENTIFY_OFF_MS` (3000). If the light does not stay lit during the "on"
part, make it longer; if the blink is too slow to spot, make both shorter. To try values
by hand at headset (replace `sdX` with the disk, `lsblk -o NAME,SERIAL,LABEL` shows it):

```bash
# what 321Backup runs: 20 s, 500 ms on, 3000 ms off (read-only)
sudo /usr/local/sbin/321backup-helper identify /dev/sdX 20 500 3000

# the same rhythm with plain tools: 0.5 s of reading, 3 s pause, 6 times
for i in $(seq 1 6); do
  sudo timeout 0.5 dd if=/dev/sdX of=/dev/null bs=1M count=4096 skip=$((RANDOM)) iflag=direct status=none
  sleep 3
done
```

Press Ctrl-C to stop either one. The reads bypass the page cache (`iflag=direct`) and
start at a random place in the first 32 GiB of the SSD, so they really reach the disk
and light the bay (keep `skip=$((RANDOM))` for SSDs of 40 GB or more; on a smaller one
dd may start past the end, read nothing, and the light stays off).

---

## Drive health (SMART)

Every SSD keeps its own health record (SMART): how long it has been powered on, how much
has been written to it, how worn its flash is, how hot it got, and counts of errors it
had to deal with. 321Backup reads that record through the dock and tells you, in plain
words, when an SSD should be watched or replaced — before it loses a backup.

**When it is read.** Reading only asks the SSD for its record (about a second); nothing
is written and nothing is mounted.

| When | Which disks |
|---|---|
| A drive is put in the dock (or initialized) | Registered 321Backup drives, once their identity is confirmed. Never blank or foreign SSDs automatically. |
| After each sync | The drive that was synced, once the copy has finished. |
| Every day at 06:15 (`SMART_DAILY_TIME`) | Every registered drive in the dock. |
| **Read SMART now** (drive page) / **Read SMART** (dock card) | Any SSD in the dock, blank and foreign ones too (only registered drives are stored). |

SMART is **never read while a job is running on that drive** (a copy, verify, repair…)
or while it is mounted. SATA SSDs answer such reads fine during a copy, but the dock's
USB bridge is the weak link: some bridges reset when these commands arrive under heavy
load, and a reset would break the copy. A reading in the middle of a copy is worth
nothing anyway, because one is taken right after it. An automatic reading that finds
the drive busy tries again every 30 minutes, up to 6 times (a just-initialized drive is read as
soon as the dock check lists it, within seconds). Automatic readings also wait while a job is
running on **another** drive in the dock (the bays may share one USB bridge) and try
again every 15 minutes; so does a reading that finds the helper busy with another
drive (a filesystem check, an initialize). A copy that starts while a reading is under
way waits for it to finish (about a second) before it mounts the drive. **Read SMART
now** is only refused while that drive itself is busy.

**What you see.**

* Each drive card on the dashboard has a **Health** line: `SMART OK`, `SMART WARN` or
  `SMART FAIL`, with the wear (`· wear 3%`). The Drives list shows the same badge.
* Each drive's page has a **Health (SMART)** card: the verdict and what is wrong, key
  numbers (power-on time, power cycles, life used, data written against the rated
  endurance, temperature, reallocated/pending/uncorrectable sectors, link errors,
  unexpected power losses, the last self-test), a **life forecast**, small history
  charts (life used, data written, temperature) and the full attribute table. Anything
  the SSD does not report is shown as *not reported* — that is not an error.
* Warnings and errors appear in the banner on every page, in the event feed and in
  syslog. A SMART **error** turns Uptime Kuma DOWN.
* **Run short self-test** asks the SSD to test itself for about 2 minutes. It only reads
  its own flash, never changes any data, and backups can continue; the result is read
  automatically afterwards. Pulling the drive meanwhile only cancels the test.

**What the verdicts mean** (details and what to do: [docs/OPERATIONS.md](docs/OPERATIONS.md#drive-health-smart)):

| Verdict | Cause |
|---|---|
| `SMART FAIL` | The SSD's own check says FAILED, an attribute is past its failure threshold, the last self-test failed, sectors are pending (more than one, or one that is still there at the next reading), uncorrectable errors rose, or 95 % of its life is used. **Replace this drive.** A drive whose own check says FAILED is no longer offered by *Which drive do I take?*. |
| `SMART WARN` | Reallocated sectors, reserve blocks, program/erase failures or bad blocks rose in the last 7 days (or any reallocated/uncorrectable count at all), link (CRC) errors rose — **the dock bay or connector, not the SSD** —, the temperature is above 60 °C (it stays a warning until the SSD is 3 °C below that), 80 % of its life is used, a single pending sector appeared (some drives, e.g. the Crucial MX500, report one briefly during background work), or it lost power unexpectedly while it was in use (see *removed too early*). |
| `SMART OK` | Nothing to report. |

**Life forecast.** Once there are readings at least 7 days apart, 321Backup fits a
straight line through *life used* and through *data written* and says when each will
reach 100 % / the rated endurance: "About 40 years left at the current rate (writes
12.3 GB/day of 300.0 TB rated)". The Samsung 870 EVO 500GB is rated for 300 TB written
(TBW); other models are looked up in a small table, or set `SMART_RATED_TBW`. Before that
it says "Not enough history yet". Life used is a whole percent, so a single 1 % step in
the first weeks is not extrapolated (it would say "about 3 years"); the data-written
estimate is used until life used has risen by 2 % or over 90 days.

If a drive is pointed at another SSD (a restored clone accepted on the dashboard), its
health history starts again: the old SSD's readings are kept but no longer counted.

**Settings** (Settings → Drive health): `SMART_ENABLED` (on), `SMART_DAILY_TIME`
(06:15), `SMART_TEMP_WARN_C` (60), `SMART_WEAR_WARN_PCT` (80), `SMART_RATED_TBW`
(0 = by model).

**By hand.** The same read-only report on headset:

```bash
sudo smartctl -x -d sat /dev/sdX                          # readable
sudo /usr/local/sbin/321backup-helper smart /dev/sdX      # the JSON 321Backup reads
sudo /usr/local/sbin/321backup-helper smart-test /dev/sdX short
```

The helper only accepts whole USB disks on the pinned dock, never a system disk and never
a disk with a mounted filesystem; it waits at most 3 seconds for other drive operations
(then exits with code 75, "busy, try again"), gives `smartctl` 60 seconds, and accepts
only the short self-test.

**API.** `GET /api/drives/<id>/health` (newest reading with attributes, history,
forecast), `POST /api/drives/<id>/health/read`, `POST /api/drives/<id>/health/selftest`,
`POST /api/devices/health/read` (`{"device_key": ...}`, any dock disk); `/api/devices`
and `/api/status` carry a `smart` summary per device.

---

## Encryption and keys

The SSDs leave the building, so 321Backup encrypts them (LUKS2, AES-XTS, the Linux
standard). A drive that is lost or stolen is unreadable without a key. Everything is done
on the **Keys** page and on each drive's page.

### The keys

| Key | What it is | Where it lives | Used for |
|-----|------------|----------------|----------|
| **headset's key** | 64 random bytes | `/etc/321backup/keys/headset.key`, root only (0400). The web app never sees it. | every copy, verify and restore, automatically |
| **recovery passphrase** | `XXXX-XXXX-XXXX-XXXX-XXXX-XXXX` (120 bits), one for all drives | on paper, with you; also root-only on headset | opening a drive **without headset** (any Linux computer) |
| **personal key** (optional) | a passphrase for one drive | on paper | handing one drive to someone |

Each key sits in its own *key slot* on the drive. The slots all unlock the same
**master key**, which is what really encrypts the data. That is why a key can be added,
replaced or removed in a second without rewriting the drive.

### Setting it up

1. `install.sh` checks that `cryptsetup` is installed and creates headset's key.
2. Open **Keys** → **Make the recovery passphrase**. Write it down, then type its last
   group to confirm. It is shown **once**.
3. New SSDs are now initialized encrypted (setting `ENCRYPT_NEW_DRIVES`, on by default).
   Existing drives: **Encrypt in place** on the drive's page. The backups stay on the
   drive. The whole SSD is read and rewritten, which takes hours for a large one, and
   nothing else uses the drive meanwhile. If it is interrupted (power, unplugged), it
   resumes the next time the drive is in the dock. The drive keeps its name, its UUID and
   its mount folder.

A drive is never encrypted unless the recovery passphrase is set, so a drive never
depends on headset alone.

### What happens on every insert

Before the copy, a **key check** runs on each encrypted drive. It:

* adds headset's current key and the current recovery passphrase if either is missing,
* removes keys that were replaced,
* saves a header backup to `/etc/321backup/luks-headers/<uuid>.img` (root only),
* records the slots (no secrets) shown on the drive page and on Keys.

### Changing keys

* **New recovery passphrase** (lost the paper, or someone left): drives in the dock get it
  at once, the others when they come back. The old passphrase is removed from each drive
  at that moment, so keep the old paper copy until every drive has been back (Keys shows
  which ones still need updating).
* **Replace headset's key**: the same, but automatic. The previous key is kept so that
  drives that are away can be moved to the new one when they come back. Delete it on
  Keys when every drive has the new key.
* **Personal key**: drive page → *Add personal key*. It is shown once. *Remove* deletes
  it from the drive.
* **New master key** (drive page): every block is decrypted and encrypted again with a new
  master key, in place (hours, resumable, the backups stay). You only need it if an old
  copy of the drive's header with a key you no longer trust may exist. **Personal keys
  are removed**; headset's key and the recovery passphrase are added back.
* **Crypto-erase** (drive page): every key slot is destroyed in seconds. The data on the
  SSD can never be read again. Use it before retiring or handing over a drive.
  Crypto-erase and the new master key ask you to type the drive's name.
* **How long it takes**: an encryption or a new master key reads and rewrites the whole
  SSD, empty space included, so a 500 GB drive takes about 35-60 minutes on USB 3 and
  around 4-7 hours at USB 2 speed, however little is stored on it. The job page, the
  dashboard and the SSH readout show the percentage, speed and time left. A bay
  connected at USB 2 speed is marked **USB 2** on the dashboard.
* **Cancel**: an encryption or new master key in progress can be cancelled on its job
  page. It stops at a safe point and resumes when started again or next docked (a
  filesystem shrink at the start of an encryption is always finished first). An
  encryption requested for a drive that is away can be cancelled before it starts.
* **Until a new master key or an encryption has finished, only headset's key opens the
  drive** (cryptsetup cannot carry the recovery passphrase through it). Such a drive is
  marked *re-keying* / *encrypting* and is never suggested in *Which drive do I take?*.
  Let it finish (dock it) before taking it offsite.
* Passphrase slots use argon2id with 256 MiB of memory. Slots made by an earlier version
  use 1 GiB; they still work, and are replaced with 256 MiB ones when added again.

**Test a passphrase** on Keys tells you which slot of a docked drive a passphrase opens.
Nothing is changed.

### Opening a drive without headset

On any Linux computer with `cryptsetup`:

```bash
sudo cryptsetup open /dev/sdX1 backup
```

```bash
sudo mount -o ro /dev/mapper/backup /mnt
```

Type the recovery passphrase (or a personal key) when asked. The nights are under
`/mnt/321backup/nights/`. When you are done:

```bash
sudo umount /mnt && sudo cryptsetup close backup
```

### Good to know

* **There is no login.** Anyone who can open the web UI can add a key to a drive, replace
  keys or crypto-erase a drive. Passphrases shown on the page travel over plain HTTP.
  Limit port 5321 (see [Security notes](#security-notes)), and close the page once the
  passphrase is on paper.
* Passphrases the app generates exist only in the response and, until you confirm them,
  in memory (15 minutes at most). They are never logged, written to the database, sent
  to syslog or put into events.
* The recovery passphrase is also stored root-only on headset, so drives that were away
  get a new one automatically. This adds no exposure: root on headset can already open
  every drive with headset's key.
* A drive whose keys none of the stored keys open (for example one encrypted elsewhere)
  is reported (ERROR `DRIVE_KEYS_PROBLEM`) and not used.
* Events: `KEYS_RECOVERY_CHANGED`, `KEYS_HEADSET_ROTATED`, `KEYS_PREV_FORGOTTEN`,
  `DRIVE_KEYS_UPDATED`, `DRIVE_KEY_ADDED`, `DRIVE_KEY_REMOVED`, `DRIVE_ENCRYPTED`,
  `DRIVE_REKEYED`, `DRIVE_CRYPTO_ERASED`, `DRIVE_KEYS_PROBLEM`.

---

## Status readout over SSH

A read-only status board for any terminal: leave it open on a spare screen next to the
dock, or check headset from a laptop without a browser.

![The status readout at 120×30, as on a wall screen](docs/img/terminal-wall-120x30.png)

```bash
ssh -p 5322 status@headset
```

Any user name works and there is no password (like the web page). The first time, ssh
asks you to accept headset's host key; the key is created once (`data/ssh_host_key`) and
kept, so you are not asked again after a restart or upgrade. To compare the
fingerprint ssh shows: `ssh-keygen -lf ~/321Backup/data/ssh_host_key` on headset (the
service log also prints it at every start).

**What it shows.** The four bay boxes come first and fill the screen; it redraws when
you resize the window. The default layout is made for a wide, short wall screen (for
example the lower third of a portrait 1080p monitor, about 110–135 columns × 28–36 rows):

* **Top bar:** `321Backup <version> · <host>`, overall **HEALTH** (`OK` green, `WARN`
  yellow, `DOWN` red — the same as the dashboard banner and Uptime Kuma), the next
  scheduled copy and verify restore, `REFRESH HOLD` while the 02:00 refresh is held,
  and the clock.
* **The bays:** four boxes, 2×2, across the whole width. In a wide, short box (a wall
  strip) the drive name and a big SAFE TO REMOVE / DO NOT REMOVE badge are on the left
  and the details on the right; taller boxes stack them. A bay's number comes from its
  USB name when the dock's bays are ports 1–4 of one hub (`usb 2-1.3` is bay 3) or LUNs
  0–3 of one bridge; otherwise the bay names seen in this dock are remembered and sorted.
  Either way an empty bay keeps its place. Check once that the numbers match the physical
  bays ([docs/HARDENING.md](docs/HARDENING.md), step 5c). Each box: the drive name (or *empty*, *blank
  SSD — not initialized*, *foreign disk — ignored*, *IDENTITY CONFLICT* in red), a big
  badge: **TAKE THIS ONE / SAFE TO REMOVE** in green (with a green border) on the drive
  *Which drive do I take?* picks, **SAFE TO REMOVE** in blue on the other safe drives,
  **DO NOT REMOVE** in red (the border turns red while it is busy), what it is doing (idle, copying a night with a progress bar, verifying,
  scrubbing, fsck, waiting), its newest and oldest night and number of nights, a
  **Space** bar like the web dashboard's (cyan used, green free for backups, yellow the
  reserve, with `used … free … rsv 10%` under it), the
  SMART summary (`SMART OK` / `WARN` / `FAIL`, wear, temperature), the last error for
  that drive in red, a blinking marker while **Identify** blinks its light, and **TAKE
  THIS ONE** on the drive *Which drive do I take?* picks. Long lines wrap inside narrow
  boxes. More than four disks are listed under the bays (*Also connected*).
* **Under the bays:** the **alerts** (the banners of the web page, red or yellow; up to 3
  lines, or *No alerts. Everything is fine.*), then the **log**: the newest 3 events.
* **Bottom:** the keys, and the off-site drives with their newest night and its age
  (`Offsite: Grey-3 (newest 11-23, 9 days)`).

**Log size** (`l` key, or Settings → Status readout → *Log on the readout*,
`TERMINAL_LOG`): `small` (the default above), `off` (bays and alerts only), `big` (the
older layout: bays 2×2 on the left, a large alerts and log column on the right; needs
110×30, smaller windows keep the bays).

![Log off](docs/img/terminal-wall-120x30-logoff.png)

Windows narrower than 72 columns or shorter than 16 rows get a compact one-line-per-drive
list; below 40×10 it asks
for a bigger window. It refreshes every 2 seconds (`TERMINAL_REFRESH_SECONDS`) and only
sends the lines that changed, so it is fine over a slow link and can stay open all day.

![The status readout at 160×45](docs/img/terminal-160x45.png)

![Log: big, at 120×34](docs/img/terminal-120x34-logbig.png)

**Keys:** `q` quit · `l` log size: small → off → big · `p` pause the **log** to read it (`LOG PAUSED` in the top bar; the
bays, their SAFE TO REMOVE / DO NOT REMOVE badges and the alerts stay live, and the log
resumes by itself after a minute) · `w` wrap long log lines (the key bar shows
`Wrap: off` / `Wrap: on`; big log only) · Ctrl-C / Ctrl-D quit. Everything else you type is ignored.

**Terminal tips.**

* **Windows Terminal / PowerShell:** `ssh -p 5322 status@headset` works as is.
* **PuTTY:** Host `headset`, Port `5322`, Connection type SSH; under Connection → Data
  enter any auto-login user name (e.g. `status`). Window → Translation must be **UTF-8**
  (the default) for the line-drawing boxes; otherwise log in as **`ascii`**, which draws
  with `+ - |` instead. Window → Columns/Rows 120×30 or more.
* **macOS Terminal / Linux:** works as is. A `dumb` or `vt100` terminal type, or a
  non-UTF-8 `LANG` sent by the client, gets plain ASCII automatically; Settings → Status
  readout → *Plain ASCII boxes* forces it for everyone.
* Only the 16 standard colors are used, so it looks the same in every terminal.
* `ssh -p 5322 status@headset anything` (or `ssh -T`) prints one plain-text snapshot and
  exits: handy for a quick look from a script. The command itself is never run.

**Security.** No password, but it can only be looked at:

* It is a status board, not a shell: commands are never run, and file transfer (sftp,
  scp), port forwarding (`-L`, `-R`, `-D`), agent and X11 forwarding are refused.
* Names, messages and alerts are cleaned of control characters before they are drawn,
  so data cannot send escape sequences to your terminal.
* At most 8 viewers at once (`TERMINAL_MAX_SESSIONS`; the next one gets a one-line
  "too many viewers" message), at most 4 connections from one address and 2 sessions
  per connection. The login must finish within 10 seconds, and a connection with no
  open session is closed after a minute. Dead connections are dropped by keepalives; a
  viewer that stops reading (more than 1 MiB waiting for it) or floods input (keys or
  window resizes) is disconnected. There is no idle timeout for a viewer that is
  watching. Each connection is logged (`TERMINAL_CONNECT` / `TERMINAL_DISCONNECT`,
  INFO, in the feed at most once a minute per client); the SSH library's own per-
  connection log lines are turned off, so a client cannot fill the journal.
* It shows what the dashboard shows (drive names, serial numbers, events) to anyone who
  can reach the port. **Keep it on the trusted VLAN**, like port 5321: limit it with the
  firewall (`sudo ufw allow from <trusted subnet> to any port 5322 proto tcp`), bind it to
  one address (`TERMINAL_BIND`), or turn it off with **`TERMINAL_SSH_PORT=0`** in `.env`.
* It is its own small SSH server inside 321Backup (asyncssh) on its own port; it has
  nothing to do with headset's sshd or your account.

**Settings:** `TERMINAL_SSH_PORT` [.env] (5322, 0 = off), `TERMINAL_BIND` [.env]
(0.0.0.0), `TERMINAL_MAX_SESSIONS` [.env] (8), `TERMINAL_REFRESH_SECONDS` (2),
`TERMINAL_LOG` (small), `TERMINAL_ASCII` (off). If the port is taken, 321Backup logs an ERROR
(`TERMINAL_LISTEN_FAILED`), keeps trying for 2 minutes (after a gunicorn reload,
`kill -HUP`, the old worker frees it within seconds; `TERMINAL_LISTENING` when it gets it) and
runs on without the readout meanwhile. While the readout should run but does not, a
yellow banner says so (Uptime Kuma stays up) and the watchdog tries to start it again
every 5 minutes (`TERMINAL_RESTARTED`); if its thread ever stops, `TERMINAL_STOPPED`
(ERROR) is logged.

---

## Patch the 02:00 refresh script

`install.sh` installs the full modified script,
[`deploy/refresh-test-db.sh`](deploy/refresh-test-db.sh), after showing you the diff
(install step 9). It is the original script with two additions, described in
[docs/SCRIPT_PATCH.md](docs/SCRIPT_PATCH.md):

1. **Hold flag.** If `/var/lib/321backup/hold-refresh` exists, the script still dumps
   production and writes the night folder (backups continue), but skips dropping and
   restoring the test databases. 321Backup sets this flag when you tick **Pause the
   02:00 refresh (hold)** on a recovery restore, so the nightly rebuild does not destroy a
   recovery in progress. Release it with **Release hold** on the dashboard or the
   Restore page. Without the patch the checkbox has no effect. (An earlier version of
   this patch exited before the dump; move it, see the patch document.)
2. **`SHA256SUMS`.** The script writes a checksum file into each night folder right
   after `pg_dump`. Every later copy (SSD, scrub, restore) is checked against those
   sums. Without it, 321Backup computes the sums itself the first time it sees a night.

---

## Weekly verify restore

Every Sunday at 23:00 (Settings → Verify Restore) the newest night on a docked SSD is
restored into the local PostgreSQL and compared with the live test databases: exact
row counts for every table, table and object counts, and database size within 10%. It
must be at most 24 h old (`VERIFY_MAX_AGE_HOURS`).

* `sidebyside` (default): restores as `<db>_321verify` next to the test copy and drops
  it afterwards (unless **Keep _321verify databases** is on).
* `replace`: restores over the test copy, the same safe way as a replace recovery (the
  old copy is kept until the restore has succeeded). It is skipped while the refresh
  hold is set.

A table that comes back empty while the test copy has rows, or a dump that has tables
but no table data (`pg_dump -s`), fails the verify and turns Kuma DOWN.

Run one by hand from the **Verify** page: **Run verify restore now**. If no SSD is docked
at 23:00 the verify is skipped (WARNING `VERIFY_NO_DRIVE`).

---

## Recovery restore

Use the **Restore** page (or **Restore this night…** on a night's page). It always
restores into headset's **local** PostgreSQL.

1. **Night**: the newest one with the data you need. Look inside it first
   ([Inspecting dumps](#inspecting-dumps-without-postgresql)).
2. **Source**: *headset* (`/home/pgbackups`, checked against its checksums) or a docked
   *drive*. The files are re-hashed before anything is restored.
   * A headset night that 321Backup has not checked yet is checked first. One it found
     **invalid** (for example a truncated dump) or that is still being written is only
     restored after you type the night's date in a second confirmation.
   * A drive copy is restored when this installation copied it (its manifest is the one
     recorded at copy time), even if headset has since re-dumped, damaged or deleted
     that night; or when its checksums match headset's for that night. A copy found on
     the drive that 321Backup cannot check (another installation's, or a forged one) is
     only restored after you type the drive's name, and then its `globals.sql` is never
     applied.
3. **Mode**:
   * **suffix** (safe): each database is restored as `<db>_rYYYYMMDD` next to the test
     copy. Nothing existing is touched: if that name already exists (an earlier
     recovery), the next free name `<db>_rYYYYMMDD_2`, `_3`, … is used.
   * **replace**: the test copy `<db>` is replaced. Type `REPLACE` to confirm. Refused
     from 01:45 until the 02:00 refresh has finished. The dump is read end to end first;
     the current `<db>` is renamed to `<db>_321old`, the dump is restored, and only when
     `pg_restore` succeeds is `<db>_321old` dropped. If anything goes wrong the
     original is put back and the job fails. This briefly needs room for both copies.
4. Tick **Pause the 02:00 refresh (hold)** if the recovery will still be going at
   02:00 (needs the script patch). The hold is set once the night has been opened and
   checked; a restore that fails before it changed anything releases it again.
5. Tick **Include globals** if roles may be missing locally.
6. **Start restore** and follow the job log. Check the data in the restored database.

**Cloning back to the main cluster is manual, on purpose.** 321Backup never connects to
the production server. The Restore page shows the commands for the databases you
picked, for example:

```bash
# On headset, after checking the restored copy:
pg_dump -Fc -d "mydb_r20261201" \
  | pg_restore -h <production host> -U postgres --clean --if-exists --no-acl -d "mydb"
# then re-apply grants on production (--no-acl) and start the applications
```

Other routes: a few tables with `pg_dump -t`; or on the production host
`psql -f globals.sql` then `pg_restore -C -d postgres <db>.dump` using the files
straight from the SSD.

Afterwards release the hold and drop the `_r` databases you no longer need.

**If headset is gone**, take any SSD to a Linux machine with PostgreSQL 17 and mount it
read-only (`sudo mount -o ro /dev/sdX1 /mnt`). Nights are plain folders in
`/mnt/321backup/nights/YYYY-MM-DD/`. Run `sha256sum -c SHA256SUMS` in a night folder,
then restore as above.

---

## Inspecting dumps without PostgreSQL

On **Nights**, open a night to browse it: the files and their checksums, then for each
dump its schemas and tables (from `pg_restore -l`), and any table's rows downloaded as
CSV. This reads the dump file with `pg_restore`; no database server is involved and
nothing is restored. Choose headset's copy or a docked drive; a drive is mounted only for
the duration of the request. At most two such reads run at a time.

From a shell the same works with the dump file alone:

```bash
pg_restore -l mydb.dump                               # table of contents
pg_restore -f - -a -t mytable -n public mydb.dump     # one table's data as SQL/COPY
pg_restore -f - -s mydb.dump | less                   # schema only
```

---

## Alerts: syslog and Uptime Kuma

**ntfy (critical only).** With a topic URL set (Settings → ntfy), the problems that need a
person go to that ntfy topic: everything that turns Uptime Kuma DOWN (failed syncs and write
errors, corrupt copies, failing SSDs, stale backups, stuck jobs...), a drive away too long,
drives not rotated off-site (`OFFSITE_WARN_DAYS`), sync retries used up, and a few one-off
errors. Each is sent once it has lasted a minute, repeated every `NTFY_REPEAT_HOURS`, and
followed by a "Resolved" message. Normal events stay in syslog only.

**Syslog.** Every event is sent to `SYSLOG_HOST:SYSLOG_PORT` with the tag `321backup`,
as one line: `CODE key=value … message`, for example
`NIGHT_COPIED drive=Blue-1 night=2026-12-01 copied 2026-12-01 to Blue-1`. The same events
appear in the dashboard's event feed. There is no e-mail.

| Code | Level | Meaning |
|---|---|---|
| `APP_START` | INFO | 321Backup started. |
| `NIGHT_FOUND` / `NIGHT_VALID` | INFO | A new night appeared on headset / passed its checks. |
| `NIGHT_INVALID` | WARNING | A night failed its checks (bad checksum, unreadable dump); it is not copied. |
| `NIGHT_FUTURE` | WARNING | A night folder dated after tomorrow; ignored. |
| `NIGHT_GONE` | INFO | A night was deleted from headset. |
| `REFRESH_PROBLEM` | WARNING/ERROR | Today's 02:00 refresh failed, did not run, or did not finish. |
| `DAILY_SYNC` / `DAILY_SYNC_CATCHUP` | WARNING | The daily sync could not be queued / runs late after a restart. |
| `NIGHT_COPIED` | INFO | A night was copied and verified on a drive. |
| `NIGHT_COPY_FAILED` / `NIGHT_VERIFY_FAILED` | ERROR | A copy failed, or failed its read-back check (the copy is discarded). |
| `NIGHT_PRUNED` | INFO | The oldest night was deleted from a drive to make room (or a delete interrupted by a crash was finished). |
| `NIGHT_REPLACED` | WARNING | A corrupt copy was replaced. |
| `NIGHT_RECOVERED` | WARNING | A verified copy left unfinished by a crash was re-checked and put in place. |
| `NIGHT_CHANGED_ON_HEADSET` | WARNING | A night was rewritten on headset after it was copied to a drive (refresh run again?). The drive copies keep the earlier dump and stay restorable. |
| `NIGHT_SHRUNK` | WARNING | A dump is less than half the size of the previous night's. |
| `NIGHT_CORRUPT` | ERROR | A scrub or restore found a damaged copy on a drive. |
| `SYNC_NO_SPACE` | ERROR | The newest night does not fit on a drive, or the drive filled up during a copy. |
| `DRIVE_INSERTED` / `DRIVE_REMOVED` / `DRIVE_FOUND` | INFO | Dock changes. |
| `DRIVE_REMOVED_UNSAFELY` / `DRIVE_REMOVED_DURING_JOB` | ERROR | A drive was pulled while mounted or in use. |
| `DRIVE_REPAIRED` | WARNING | The repair after an unsafe removal finished. |
| `DRIVE_FSCK_CLEAN` / `DRIVE_FSCK_REPAIRED` / `DRIVE_FSCK_FAILED` | INFO/WARNING/ERROR | Result of a filesystem check. |
| `DRIVE_INITIALIZING` / `DRIVE_INITIALIZED` | WARNING/INFO | A disk is being / was erased and set up. |
| `DRIVE_ADOPTABLE` / `DRIVE_ADOPTED` | WARNING | A 321Backup drive this installation does not know / was adopted. |
| `DRIVE_IDENTITY_CONFLICT` / `DRIVE_IDENTITY_ACCEPTED` | WARNING | A disk carries another drive's marker / was confirmed as that drive. |
| `DRIVE_DUPLICATE` | WARNING | Two devices carry the same drive; neither is used. |
| `DRIVE_UNRECOGNIZED` | WARNING | `321B-*` filesystem without a readable marker. |
| `DRIVE_OUTSIDE_DOCK` | WARNING | A disk does not match the dock pin; ignored. |
| `DRIVE_UNMOUNTED_AT_START` / `DRIVE_UNMOUNT_FAILED` | WARNING/ERROR | A drive left mounted was unmounted at start-up / could not be unmounted. |
| `DRIVE_EJECTED` / `DRIVE_FORGOTTEN` / `DRIVE_UPDATED` | INFO/WARNING/INFO | Actions on a drive's page. |
| `DRIVE_IDENTIFY` | INFO | A bay's light was made to blink (Identify or Which drive do I take?), with the client address. At most one is stored per minute; every one goes to syslog. |
| `DRIVE_IDENTIFY_FAILED` | WARNING | A blink ended early because the helper failed (for example the SSD could not be read); also shown on the dashboard for 10 minutes. |
| `SMART_READ` | INFO | A drive's SMART was read (syslog only, not stored in the feed). |
| `SMART_FAILED` / `SMART_ATTR_FAILING` / `SMART_SELFTEST_FAILED` / `SMART_WORN_OUT` / `SMART_PENDING` / `SMART_UNCORRECTABLE_RISING` / `SMART_SPARE_LOW` | ERROR | An SSD is failing or worn out: replace it ([Drive health](#drive-health-smart)). |
| `SMART_MEDIA_RISING` / `SMART_REALLOCATED` / `SMART_UNCORRECTABLE` / `SMART_ATTR_FAILED_PAST` | WARNING | The SSD's flash shows wear errors; watch it. |
| `SMART_PENDING_ONE` | WARNING | One pending sector appeared; an error if it is still there at the next reading. |
| `SMART_CRC_RISING` | WARNING | Link errors between the SSD and the dock: check the bay and the connector. |
| `SMART_POWER_LOSS` | INFO / WARNING | The SSD lost power unexpectedly (pulled while powered?). WARNING when it matches a drive *removed too early*; otherwise INFO (an idle SSD pulled from the dock may count one). |
| `SMART_HOT` / `SMART_WEAR` | WARNING | Above `SMART_TEMP_WARN_C` / `SMART_WEAR_WARN_PCT`. |
| `SMART_OK` / `SMART_SELFTEST` / `SMART_READ_FAILED` | INFO/INFO/WARNING | Healthy again / a short self-test was started / SMART could not be read (stored at most once a day per drive unless the reason changes). |
| `TERMINAL_CONNECT` / `TERMINAL_DISCONNECT` | INFO | A viewer connected to / left the status readout (in the feed at most once a minute per client). |
| `TERMINAL_LISTEN_FAILED` / `TERMINAL_STOPPED` / `TERMINAL_REFRESH_FAILED` | ERROR | The status readout over SSH could not start (port taken, host key), its thread stopped, or its refresh stopped (restarted at once). The web app is not affected. |
| `TERMINAL_LISTENING` / `TERMINAL_RESTARTED` | INFO / WARNING | The readout got its port after all / the watchdog started it again. |
| `JOB_QUEUED` | INFO | A job was queued. |
| `JOB_OK` / `JOB_SKIPPED` / `JOB_WARNING` / `JOB_CANCELLED` / `JOB_FAILED` | INFO/INFO/WARNING/WARNING/ERROR | A job ended. Its log lines go out as `JOB_SYNC`, `JOB_SCRUB`, `JOB_VERIFY`, … |
| `JOB_INTERRUPTED` | ERROR | A job was running when 321Backup stopped; marked failed at start-up. |
| `JOB_STUCK` | WARNING | A job has run longer than `JOB_STUCK_HOURS`. |
| `JOB_LOST` / `JOB_RUNNER_ERROR` | ERROR | The job runner lost track of a job / could not record a job's end. |
| `WATCHDOG_WORKER_RESTARTED` / `WATCHDOG_SCHEDULER` | ERROR | The watchdog restarted the job runner / the scheduler. |
| `VERIFY_RESULT` | INFO/WARNING/ERROR | Result of a verify restore. |
| `VERIFY_NO_DRIVE` / `VERIFY_POSTPONED` | WARNING | No drive for the weekly verify / it overlapped the 02:00 refresh. |
| `HOLD_ON` / `HOLD_OFF` | WARNING/INFO | The 02:00 refresh hold was set / released. |
| `RESTORE_DB` | INFO/WARNING | A database was restored by a recovery restore. |
| `RESTORE_UNCHECKED_NIGHT` / `RESTORE_UNTRUSTED_COPY` | WARNING | A recovery restore of an invalid headset night / an unverifiable drive copy was confirmed by typing. |
| `RESTORE_ROLLBACK_FAILED` | ERROR | A failed replace restore could not put the original database back; it is still there as `<db>_321old`. |
| `HOLD_STILL_SET` / `HOLD_LEFT_SET` | WARNING/ERROR | The hold is still set at start-up (ERROR if the restore that set it was interrupted). |
| `SETTINGS_CHANGED` | INFO | Settings were saved on the web page. |
| `SETTINGS_REFUSED` | WARNING | A web request tried to change a `.env`-only setting (includes the client IP). |
| `SETTINGS_MOVED_TO_ENV` | WARNING | Values an older version kept in the database are ignored; move them to `.env`. |

**Uptime Kuma.**

1. In Kuma add a monitor of type **Push**, with a heartbeat interval of about twice
   `KUMA_HEARTBEAT_MINUTES` (for example 10 minutes for the default 5). Kuma's own default
   is 60 seconds: with equal values one late push already shows as DOWN.
2. Paste its push URL into **Settings → Uptime Kuma → Push URL** and save. You can
   paste it as Kuma shows it; 321Backup fills in `status`, `msg` and `ping`. (Before
   0.6.0 it was set in `.env`; a value there is carried over once on upgrade.)
3. **Settings → Uptime Kuma → Send Test Push**.

321Backup pushes the overall health every 5 minutes and at the end of every sync,
scrub, verify and restore job. It reports **DOWN** (with the reasons in the message)
when, among others: the newest night on headset is invalid or its refresh failed;
today's 02:00 refresh failed, did not run or did not finish; the daily sync was missed;
a drive's last sync or scrub failed; a drive was removed unsafely and not yet repaired;
a filesystem needs a manual repair; an SSD's SMART shows an error (replace it); a
duplicate or conflicting drive is docked; a job
has run longer than `JOB_STUCK_HOURS`; the job runner or scheduler stopped; the hold
has been set for more than 20 h; the last verify restore failed; a drive holds a
corrupt copy; or no SSD received a night for `KUMA_STALE_HOURS` (30 h), which usually
means nobody docked one. The full list, with what clears each message, is in
[docs/OPERATIONS.md](docs/OPERATIONS.md#uptime-kuma). If Kuma itself is unreachable,
321Backup only logs it; backup jobs never fail because of Kuma.

---

## Troubleshooting

Start with `journalctl -u 321backup -n 100` and the job's log on the **Jobs** page.
[docs/OPERATIONS.md](docs/OPERATIONS.md#troubleshooting) has a longer table.

**"helper … usage:" / "root files out of date".** After `git pull`, restarting the service runs
the new app, but files installed as root (the helper in `/usr/local/sbin`, the systemd unit, the
02:00 refresh script) are only replaced by the installer. A newer app then asks the old helper
for verbs it does not know (SMART reads show `helper smart failed (exit 1): … usage: …`). Fix:
`cd ~/321Backup && sudo ./install.sh`. The dashboard shows a yellow "root files out of date"
banner whenever one of them differs from the checkout.

**Service does not start after `git pull`.** `journalctl -u 321backup -n 50` shows the
`prestart:` lines: usually `pip install` failed (no network to PyPI) after `requirements.txt`
changed. Fix the cause and `sudo systemctl restart 321backup`.

**Drive pulled too early.** The banner says which drive and which night was being
written. Put the drive back in the dock. A repair job runs before anything else uses
it: `e2fsck -p` if it was not cleanly unmounted, unfinished `*.partial` copies removed,
the interrupted nights and the newest night re-verified. The sync that follows re-copies
anything damaged while headset still has it. The banner and the Kuma alert clear when
the repair has finished. Other nights on the drive are not affected.

**Corrupted drive.** A scrub or restore that finds a damaged copy marks it **corrupt**
and keeps it; the next sync replaces it while headset still has that night. If a drive
keeps producing corrupt copies or copy errors, pruning on it pauses (**Pruning paused**
on its page) so it cannot eat good nights: check the cable and bay, then press **Sync
now** on the drive page. If the SSD is failing, copy off any night you still need,
**Forget** it, and initialize a replacement. Step-by-step:
[docs/OPERATIONS.md, Recovering a damaged drive](docs/OPERATIONS.md#recovering-a-damaged-drive).

**Filesystem check (fsck).** **Check & repair filesystem** on a drive's page runs
`e2fsck -p` (safe automatic repairs only) on the unmounted drive. 0 = clean; 1 or 2 =
errors fixed, every night on it is then re-checked. Anything worse shows **The
filesystem needs a manual repair**, Kuma goes DOWN and the drive is not used until a
check passes. Manual repair as root (drive docked, nothing using it):
`e2fsck -fn /dev/sdX1` to look, `e2fsck -fy /dev/sdX1` to repair, then press the button
again. Never run `e2fsck` on a mounted drive or `mkfs` by hand on a docked drive.

**Service crashed.** systemd restarts it after 5 s. Check why with
`journalctl -u 321backup -n 200`. On start-up, interrupted jobs are marked failed
(`JOB_INTERRUPTED`), drives left mounted are unmounted, and docked drives are repaired
and synced. If it keeps crashing, systemd gives up after 10 restarts in 5 minutes:
fix the cause, then `sudo systemctl reset-failed 321backup && sudo systemctl start 321backup`.
Common causes: `.env` edited with a typo, `data/` not writable, `SECRET_KEY` missing.

**Missed run.** If 321Backup was not running at 03:30, the daily sync runs about 90 s
after it starts (`DAILY_SYNC_CATCHUP`). If the **02:00 refresh** did not run or failed,
the dashboard and Kuma say so (checked from 03:15): look at `/var/log/pg-refresh.log`
and the script's cron entry. A held refresh (hold flag set) is not reported as missed;
release the hold when the recovery is finished.

**Every night shows log *unknown*, or no nights at all.** The service user cannot read
`/var/log/pg-refresh.log` or `/home/pgbackups`. Run `sudo ./install.sh` again; it
checks and grants read access. If it happens after a log rotation, logrotate re-created
the log without the ACL: `install.sh` prints the line to add to the logrotate rule.

**Banner *invalid settings in .env*.** A setting in `.env` has a comment on the same
line (`KEY=value   # note`). systemd keeps the comment as part of the value, so
321Backup refuses it and uses the default. Put the comment on its own line and restart.

**A restore asks you to type the night's date or the drive's name.** The night on
headset is invalid or still being written, or the drive copy was not made by this
installation and cannot be checked against headset. Pick another night or drive if you
can. If that copy is all there is, type the text to restore it anyway (side by side is
safest).

**`install.sh` refuses to run.** It says why: a job is running (wait, or `--force`),
files in `install.sh` / `deploy/` differ from git (check them with `git diff`), a file in
the app folder belongs to another user, a changed helper, sudoers rule or refresh script needs your confirmation (`--yes`
when there is no terminal), or the 02:00 refresh is running right now (wait for
`=== refresh done`).

**`sudo: a password is required` or mount errors.** The sudoers rule or the helper is
missing or for another user: run `sudo ./install.sh` again. Do not add sandboxing
options (`NoNewPrivileges`, `ProtectHome`, …) to the unit.

**Verify restore fails with an authentication or role error.** `LOCAL_PG_USER` in
`.env` must be your user name, and that role must exist as a superuser
(`sudo -u postgres psql -c '\du'`).

**Pages say `Untrusted Host header`.** Add the name or IP you use to `TRUSTED_HOSTS`
in `.env` and restart.

---

## Upgrading

```bash
cd ~/321Backup
git pull
sudo systemctl restart 321backup
```

Wait until no job is running (dashboard) first: a restart interrupts a running sync or
restore. On every start, `deploy/prestart.sh` runs as you (not root) before the app:
it runs `pip install -r requirements.txt` when that file changed, adds missing `.env`
keys and fixes file permissions; the app then updates its own database. That is the
whole upgrade for most versions.

Files installed **as root** — the privileged helper, the sudoers rule, the systemd unit
and the 02:00 refresh script — are not touched by a restart, on purpose: the service
(and the login-less web page) runs as you and can write this folder, so installing root
code from it automatically would let anyone who took over the web page become root.
When a version changes one of them, its [CHANGELOG.md](CHANGELOG.md) entry says
"run `sudo ./install.sh`" and the dashboard shows a "root files out of date" banner
until you do:

```bash
cd ~/321Backup
sudo ./install.sh
```

`install.sh` shows each change to a root file and asks before installing it, leaves
`.env` and the database alone, and restarts the service.

**Moving from an older install in `/opt/321Backup` (system user `backup321`).** Clone
into your home as above and run `sudo ./install.sh` there. It replaces the unit, helper
and sudoers rule, copies the old app database `/var/lib/321backup/321backup.db` into
`~/321Backup/data/` (once, if there is none yet and `DATABASE_URL` is not set), and takes
over `/var/lib/321backup`. Drives initialized for `backup321` are handed to your user the
first time they are mounted. Copy anything you need from `/opt/321Backup/.env` (for
example `TRUSTED_HOSTS`) into the new `.env`; `LOCAL_PG_USER` must be your user name.
When all is well: `sudo userdel backup321`, `sudo -u postgres dropuser backup321`, and
delete `/opt/321Backup`.

---

## Uninstalling

```bash
cd ~/321Backup
sudo ./install.sh --uninstall
```

This stops and disables the service, unmounts any drive still mounted, and removes
`/etc/systemd/system/321backup.service`, `/usr/local/sbin/321backup-helper` and
`/etc/sudoers.d/321backup`. It keeps the app folder (code, `.env`,
`data/321backup.db`), `/var/lib/321backup`, `/etc/321backup` (keep `install-id` if you
may reinstall), the PostgreSQL role, the read ACLs and every backup on the SSDs. It warns
if the refresh hold is still set: delete `/var/lib/321backup/hold-refresh`, or the
patched refresh script skips every night. The 321Backup version of
`/usr/local/bin/refresh-test-db.sh` stays installed; without a hold file it behaves like
the original. To go back to the original anyway:
`sudo cp -a /usr/local/bin/refresh-test-db.sh.pre-321backup /usr/local/bin/refresh-test-db.sh`.

---

## Security notes

* **There is no login, on purpose.** Anyone who can reach port 5321 can start syncs,
  restores (into the local test cluster), set the hold, initialize blank or foreign
  USB disks in the dock, and make a bay's light blink (read-only, at most 300 s, never
  on a drive in use). Keep headset on a trusted VLAN and limit the port, for example:

  ```bash
  sudo ufw allow from <trusted subnet> to any port 5321 proto tcp
  sudo ufw deny 5321/tcp
  ```

* The **status readout over SSH** (port 5322) has no password either, but is read-only:
  no commands, no file transfer, no forwarding. It shows what the dashboard shows, so
  limit port 5322 the same way, or set `TERMINAL_SSH_PORT=0`
  ([details](#status-readout-over-ssh)).
* Requests must use a known host name (`TRUSTED_HOSTS`), and state-changing requests
  must be same-origin JSON, which blocks DNS-rebinding and cross-site attacks from a
  browser. Request bodies are limited to 64 KiB.
* Settings that choose programs, folders or disks, or where restores go, come only from
  `.env` (owned by the service user, mode 0600) and `/etc/321backup/helper.conf` (root).
  The web page shows them read-only and refuses changes (WARNING `SETTINGS_REFUSED`).
  The alert destinations (syslog host/port, Kuma push URL) are editable on the page since
  0.6.0; each change is first logged as WARNING `ALERT_DESTINATION_CHANGED` to the old
  destination (the Kuma token is never logged), and Kuma itself goes DOWN when its pushes
  stop.
* A restart never installs anything as root: `deploy/prestart.sh` (run before every
  start) runs as the service user. Root files change only through `sudo ./install.sh`,
  which shows the diff and asks.
* The service runs as your user. Its only root access is the helper, through one
  sudoers line. The helper checks every argument, only acts on USB disks (and only on
  the pinned dock if a pin is set), only mounts `321B-*` ext4 filesystems at
  `/mnt/321backup/<uuid>`, and logs every action (`journalctl -t 321backup-helper`).
* **Drive keys** stay root-only in `/etc/321backup/keys`. The web app asks the helper to
  use them and never reads them. Without a login, though, anyone who can reach the web UI
  can add keys to a drive or crypto-erase it ([Encryption and keys](#encryption-and-keys)).
* Anyone who can log in as that user can use the helper and the PostgreSQL superuser
  role on the test cluster. Treat the account accordingly.
* **Trade-off of running as your own account.** Because there is no login, any flaw that
  lets someone run code inside the web app runs it as *you*. Through sudoers that still
  only reaches the helper, but it can also change files in your home: the app code, the
  venv, `~/.bashrc` (to catch your sudo password), and `install.sh` / `deploy/`, which
  the next `sudo ./install.sh` installs as root. `install.sh` therefore refuses files
  in `install.sh` and `deploy/` that differ from the git checkout or that others can
  write, and shows the difference and asks before it replaces the installed helper or
  sudoers rule. Still read `git log` / `git diff` before upgrading. The safer setup is a
  dedicated account without sudo rights of its own:
  `sudo adduser --system --group --home /srv/backup321 backup321`, clone the app as that
  user, and run `sudo ./install.sh --user backup321` from your own account.
* PostgreSQL programs are only run if they and their folder are not writable by other
  users.

---

## Settings reference

Settings marked **[.env]** are read from `~/321Backup/.env` at start-up (restart after a
change) and shown read-only on /settings. The others are edited at **/settings** and
stored in the app database. Defaults in brackets.

| Group | Settings |
|---|---|
| Source | `SOURCE_ROOT` [.env] (/home/pgbackups) · `REFRESH_LOG` [.env] (/var/log/pg-refresh.log) · `REQUIRE_REFRESH_DONE` (on: copy only nights logged `=== refresh done` with no `ERROR:`) · `PG_BIN_DIR` [.env] (/usr/lib/postgresql/17/bin) |
| Drives | `DRIVE_BACKEND` [.env] (linux) · `SIM_DRIVE_ROOT` [.env] · `MOUNT_ROOT` [.env] (/mnt/321backup, fixed for linux) · `DRIVE_TRANSPORTS` [.env] (usb only) · `DRIVE_EXCLUDE` [.env] · `DRIVE_ALLOWED_MODELS`, `DRIVE_ALLOWED_PATHS` (dock pin, in helper.conf) · `DRIVE_POLL_SECONDS` (10) · `INSERT_SETTLE_SECONDS` (30) · `RESERVE_PERCENT` (10) · `DRIVE_AWAY_WARN_DAYS` (14, 0 = off) · `OFFSITE_WARN_DAYS` (7, 0 = off) · `IDENTIFY_SECONDS` (30, 1–300) · `IDENTIFY_ON_MS` (500, 100–5000) · `IDENTIFY_OFF_MS` (3000, 100–5000) · `FULL_READ_VERIFY` [.env] (on; a banner shows while it is off) |
| Drive health | `SMART_ENABLED` (on) · `SMART_DAILY_TIME` (06:15) · `SMART_TEMP_WARN_C` (60, 30–90) · `SMART_WEAR_WARN_PCT` (80, 1–99; 95 % is always an error) · `SMART_RATED_TBW` (0 = by model; 870 EVO 500GB: 300) |
| Encryption | `ENCRYPT_NEW_DRIVES` (on; only once a recovery passphrase is set) |
| Schedule | `DAILY_SYNC_TIME` (03:30) · `SYNC_ON_INSERT` (on) · `SYNC_RETRY_ENABLED` (on) · `SYNC_RETRY_MAX` (10) · `SYNC_RETRY_MINUTES` (2) · `JOB_STUCK_HOURS` (6) · `SCRUB_INTERVAL_DAYS` (30) |
| Verify Restore | `VERIFY_ENABLED` (on) · `VERIFY_DAY` (sun) · `VERIFY_TIME` (23:00) · `VERIFY_MAX_AGE_HOURS` (24) · `VERIFY_MODE` (sidebyside) · `VERIFY_KEEP_DBS` (off) · `VERIFY_SIZE_TOLERANCE_PCT` (10) · `RESTORE_JOBS` (2) · `LOCAL_PG_HOST` [.env] (empty = Unix socket) · `LOCAL_PG_PORT` [.env] (5432) · `LOCAL_PG_USER` [.env] (set to your user by install.sh; empty = the service user's name) · `HOLD_FLAG_PATH` [.env] (/var/lib/321backup/hold-refresh) |
| Syslog | `SYSLOG_ENABLED` (on) · `SYSLOG_HOST` (10.201.2.102) · `SYSLOG_PORT` (514) · `SYSLOG_PROTOCOL` (udp) · `SYSLOG_FACILITY` (local0) · `SYSLOG_TAG` (321backup) · `SYSLOG_FORMAT` (rfc5424) |
| Uptime Kuma | `KUMA_PUSH_URL` (empty = off) · `KUMA_HEARTBEAT_MINUTES` (5) · `KUMA_STALE_HOURS` (30) |
| ntfy | `NTFY_URL` (topic URL, empty = off) · `NTFY_TOKEN` (optional) · `NTFY_PRIORITY` (high) · `NTFY_REPEAT_HOURS` (24, 0 = once) · `NTFY_SEND_RESOLVED` (on) |
| Status readout | `TERMINAL_SSH_PORT` [.env] (5322, 0 = off) · `TERMINAL_BIND` [.env] (0.0.0.0) · `TERMINAL_MAX_SESSIONS` [.env] (8) · `TERMINAL_REFRESH_SECONDS` (2) · `TERMINAL_LOG` (small) · `TERMINAL_ASCII` (off) |

Process settings in `.env` only: `SECRET_KEY`, `DATABASE_URL` (default
`data/321backup.db` in the app folder), `TRUSTED_HOSTS`, `ALLOW_SIM_BACKEND`,
`HELPER_CONF`, `INSTALL_ID_FILE`, `TERMINAL_HOST_KEY` (default `data/ssh_host_key`).
Times are headset's local time.

---

## Verification levels

1. **Checksums at the source.** Each night gets a SHA-256 for every file, from the
   patched 02:00 script or computed by 321Backup the first time it sees the night. A
   night whose files do not match, whose dumps `pg_restore` cannot read end to end
   (always checked here, whatever `FULL_READ_VERIFY` says), or whose dumps have tables
   but no table data, is *invalid* and never copied. If a night is rewritten later under
   the same date, its earlier checksums are kept, so copies made before stay restorable.
2. **Checked while copying.** Each file is hashed as it is copied.
3. **Read back from the SSD.** The SSD is unmounted and mounted again (so the next read
   really comes from the SSD), and every file is hashed again.
4. **The dump opens.** `pg_restore -l` reads each dump's table of contents.
5. **The whole dump reads.** `pg_restore -f /dev/null` decompresses each dump end to end
   (`FULL_READ_VERIFY`).

   Only a copy that passes 2 to 5 gets its `manifest.json` and its final folder name; a
   half-finished copy is a `*.partial` folder and is removed (one that already has its
   manifest is re-verified in full and put in place). When a bad copy is replaced, it is
   moved aside as `<night>.replaced` and deleted only once the new copy is in place.
6. **Scrub.** Every 30 days each docked drive repeats 3 to 5 for all its nights. A
   damaged copy is marked **corrupt** and kept; the next sync replaces it.
7. **Verify restore.** Weekly, see [above](#weekly-verify-restore).

---

## How it is built

```
 02:00  refresh-test-db.sh (root, cron) ─► /home/pgbackups/YYYY-MM-DD/, /var/log/pg-refresh.log
                                           reads /var/lib/321backup/hold-refresh (patch)
 321backup.service (User=<you>, ~/321Backup)
   gunicorn --workers 1 (gthread) ─► Flask app: pages + /api JSON, no login, Host/Origin guard
     scheduler: dock poll 10 s · daily sync 03:30 · verify Sun 23:00 · Kuma 5 min · watchdog 1 min
     job runner: one job at a time (sync, scrub, repair, fsck, verify, restore, initialize)
     SQLite ~/321Backup/data/321backup.db (settings, drives, nights, jobs, events)
     status readout: asyncssh server on :5322 in its own thread/event loop (read-only view)
   sudo -n /usr/local/sbin/321backup-helper probe|mount|umount|fsck|init|identify   (only root command)
 Dock: one USB disk per SSD ─► ext4 "321B-<name>", marker /.321backup/drive.json,
       nights in /321backup/nights/YYYY-MM-DD/ {files, SHA256SUMS, manifest.json}
```

Code: `app/services/` holds the logic (`source.py`, `sync.py`, `scrub.py`, `repair.py`,
`restore.py`, `drive_manager.py`, `drives/linux.py`, `drives/sim.py`, `kuma.py`,
`alerts.py`, `watchdog.py`, `scheduler.py`, `jobs.py`, `identify.py`, `take.py`,
`health.py`, `terminal.py` and `terminal_view.py` for the SSH status readout),
`app/routes/` the pages and API.
[docs/DESIGN.md](docs/DESIGN.md) is the design contract.

---

## Development and tests

```bash
git clone <repo-url> 321Backup && cd 321Backup
python3 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/python -m pytest -q        # simulated drives and throw-away PostgreSQL 16 clusters
```

The tests need the PostgreSQL 16 server programs in `/usr/lib/postgresql/16/bin`.

To click around with demo data (5 nights of real dumps, a refresh log, two blank
simulated SSDs and a throw-away cluster):

```bash
venv/bin/python tests/make_demo_data.py --out devdata --nights 5 \
    --pg-bin /usr/lib/postgresql/16/bin --start-cluster devdata/pgcluster > devdata/demo.env
set -a; . devdata/demo.env; set +a
FLASK_ENV=development SECRET_KEY=dev venv/bin/python run.py     # http://127.0.0.1:5321
venv/bin/python tests/make_demo_data.py --pg-bin /usr/lib/postgresql/16/bin --stop-cluster devdata/pgcluster
```

With `DRIVE_BACKEND=sim`, every folder in `SIM_DRIVE_ROOT` is one SSD in the dock. A
`size_bytes` file sets its capacity. Deleting a folder, or renaming it to start with
`.`, "pulls" that SSD; creating one "inserts" it. A folder with an `fstype` file (for
example `ntfs`) acts as a foreign disk. SMART: a simulated SSD reports the real 870 EVO
fixture by default; a `smart` file naming a fixture in
`app/services/drives/smart_fixtures/` (`samsung_870evo_degrading`,
`samsung_870evo_failed`, `crucial_mx500`, `kingston_a400`, `nvme`, `missing_fields`, …)
or a `smart.json` file (any `smartctl -x -j` output) changes that, and a `smart_error`
file makes reading fail with its text. The development database is
`devdata/321backup_dev.db`. The development server also starts the SSH status readout,
on 127.0.0.1:5322 unless `TERMINAL_BIND` is set (`ssh -p 5322 status@localhost`;
`TERMINAL_SSH_PORT=0` turns it off). `run.py` listens on 127.0.0.1 unless `FLASK_HOST` is set,
and the debugger is on only with `FLASK_DEBUG=1`.

### Versions

Every change that reaches `main` bumps the version in `app/__version__.py` and adds a
dated section to [CHANGELOG.md](CHANGELOG.md): the patch number for fixes (0.4.0 →
0.4.1), the minor number for new features (0.4.x → 0.5.0). The web UI shows the
version next to the name, and the service logs it at start (`APP_START`), so what
headset runs can always be told from what is on GitHub.

Further reading: [docs/OPERATIONS.md](docs/OPERATIONS.md),
[docs/SCRIPT_PATCH.md](docs/SCRIPT_PATCH.md), [docs/DESIGN.md](docs/DESIGN.md),
[CHANGELOG.md](CHANGELOG.md).
