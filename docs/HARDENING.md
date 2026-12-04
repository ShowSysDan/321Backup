# 321Backup hardening report

This report is for the person who runs 321Backup on **headset**. It explains, in
plain terms, how 321Backup protects your backups and your machine, what was tested,
and what still has to be checked on the real hardware. It covers version 0.2.1.

Sections:

1. [How 321Backup knows which disks are its SSDs](#1-how-321backup-knows-which-disks-are-its-ssds)
2. [Remote code execution audit](#2-remote-code-execution-audit)
3. [Memory and resource soak](#3-memory-and-resource-soak)
4. [Devil's-advocate scenarios](#4-devils-advocate-scenarios)
5. [Remaining limitations, and what to test at headset](#5-remaining-limitations-and-what-to-test-at-headset)

---

## 1. How 321Backup knows which disks are its SSDs

**Short version:** 321Backup only writes to, deletes from or erases a disk when
several independent facts agree, and it never decides on its own to take over a
disk. Any other USB disk you plug in is shown on the dashboard and left alone.

### What makes a disk "one of ours"

When you **Initialize…** an SSD, 321Backup records three things about it in its own
database, and writes a small marker file onto the SSD:

| Recorded | Where | Why it matters |
|---|---|---|
| Filesystem UUID | app database and marker | Changes every time a disk is formatted. A different disk, or the same disk re-formatted, has a different one. |
| Serial number | app database | Burned into the SSD. A copied filesystem on another SSD has the right UUID but the wrong serial. |
| Drive id, name, installation id | marker `/.321backup/drive.json` | Says which drive this is and which 321Backup installation wrote it (`/etc/321backup/install-id`). |

A disk is used automatically (synced, checked, pruned) only when **all** of these hold:

* its filesystem UUID matches a registered drive, and its serial matches too (when
  both are known);
* the marker on the disk names that same drive. The marker is read **without
  mounting** the disk first (`debugfs` in the privileged helper), and read again
  after mounting;
* it is the only device carrying that filesystem (a `dd` clone makes **both**
  copies unusable until one is removed);
* it is a USB disk, and, if you set the dock pin in `/etc/321backup/helper.conf`,
  it sits in the Blackmagic dock.

Everything else is only **listed**, with a label that says what it is: *blank*,
*foreign* (holds other data), *unrecognized* (a `321B-` label but no readable
marker), *unregistered* (another 321Backup installation's drive), *identity
conflict* (carries a registered drive's marker but is a different disk), *duplicate*,
or *not on the pinned dock*.

### Why it will not take over a random USB drive

* **Nothing is ever formatted automatically.** Initializing is a button, and you
  type the drive name twice. A disk that holds any data also needs its **serial
  number typed**.
* **The disk is checked again right before it is erased**, inside the job (serial,
  size, `/dev` path, filesystem, kind), and once more by the privileged helper as
  root (serial and size, USB only, on the pinned dock, no partitions in use, and,
  without the serial confirmation, no signature or data at either end of the disk).
  If you swapped disks while the job waited in the queue, nothing is erased.
* **The helper is the only root access** the app has (one sudoers line). It accepts
  only a fixed set of verbs (`probe`, `mount`, `umount`, `fsck`, `init`, `identify`,
  `smart`, `smart-test`, `check-pin`) and checks every argument itself. `smart` only
  reads (`smartctl -x -j`), `smart-test` only accepts the drive's non-destructive short
  self-test; both refuse system disks and disks outside the pinned dock, wait at most
  3 s for the helper lock and give `smartctl` 60 s. It only mounts `321B-*` ext4 filesystems, always at
  `/mnt/321backup/<filesystem uuid>`, with `nosuid,nodev,noexec`.
* **The only automatic registration** is the "lost app database" case: a marker that
  THIS installation wrote (same installation id) for exactly this filesystem. That
  is logged as a WARNING (`DRIVE_ADOPTED`).
* **Paths on an SSD are never trusted.** Symbolic links inside a drive's folders are
  refused, so a crafted SSD cannot make 321Backup write or delete outside itself.

---

## 2. Remote code execution audit

### The attack surface

321Backup has **no login, on purpose**. So the question is: what can someone who
can reach port 5321 (or who controls what is on an SSD) make it do?

| Entry point | Who can use it | What it can touch |
|---|---|---|
| Web pages and JSON API on port 5321 | anyone on the network who can reach headset | start syncs, scrubs, restores into the **local test cluster**, set the refresh hold, initialize blank or foreign USB disks (with typed confirmations), browse and export dumps as CSV, edit operational settings |
| SSH status readout on port 5322 (0.3.0) | anyone on the network who can reach headset (no password) | **read-only**: sees what the dashboard shows (drive names and serials, states, alerts, the event feed). Cannot run commands, transfer files or forward ports |
| An SSD that comes back from off-site | whoever had it | files in its night folders, its marker, manifests, dumps and `globals.sql` |
| Night folders in `/home/pgbackups` | root's 02:00 script | trusted (written on headset itself) |
| `.env`, `/etc/321backup/helper.conf` | the service account / root | programs, paths, drive filters, local PostgreSQL |
| Alert destinations (syslog host/port, Kuma URL) | anyone who can open the web page (since 0.6.0) | where alerts go; each change logged to the old destination first (`ALERT_DESTINATION_CHANGED`) |
| `deploy/prestart.sh` | the service account | runs before every start, **as the service account only** (never `ExecStartPre=+`) |
| `install.sh` and `deploy/` | the service account (they live in its home) | installed **as root** by `sudo ./install.sh` |
| The refresh hold flag | the service account | read by root's 02:00 script |

### What was found and fixed

Three audits and two red-team rounds looked for ways to run code, read files, erase
disks or silence monitoring. Everything below is fixed and has a regression test.

| Finding | What could happen | Fix |
|---|---|---|
| Path and program settings editable over the web (RCE-1..4, CFG-1) | Point `PG_BIN_DIR` at a script and it runs; point paths at other files to delete or overwrite them; point syslog/Kuma elsewhere to silence alerts. | These settings come only from `.env` / `helper.conf`. The web page shows them read-only and refuses changes (logged with the client address). PostgreSQL programs are refused when others can write them or their folder. |
| Kuma push URL used as a server-side request (SSRF-1) | Use the Test button to read internal web pages. | URL is `.env`-only, redirects are not followed, response bodies are never shown. |
| Drive copies restored as superuser (TRUST-1) | A forged night on an off-site SSD could run SQL as the PostgreSQL superuser (and from there, programs as the `postgres` user). | A drive copy is restored only if this installation made it or its checksums match headset's. |
| **Forged night trusted after the automatic scrub (DL-3, new)** | The scrub erased the "adopted" note that the trust check relied on; a forged `globals.sql` then created a superuser role. | Where a copy came from is now a separate field (`origin`: copied or adopted) that only the copy and adoption code set. An adopted copy is restored only when its checksums match headset's, or after you type the drive's name; its `globals.sql` is then never applied. |
| `.env` inline comments (OPS-5, new) | `HOLD_FLAG_PATH=… # note` became a different path, so a "hold" silently held nothing. | Comments moved to their own lines in `.env.example`; values with `#` or spaces are refused with a banner; a refresh script that checks a different hold path than the app writes raises a DOWN alert. |
| `install.sh` installs files the service account can change (OPS-6, new) | Code running as the service account edits `deploy/321backup-helper`; the next `sudo ./install.sh` installs it as root. | `install.sh` removes group/other write permission in the app folder, refuses `install.sh` / `deploy/` files that differ from git or belong to another user, and shows the diff and asks before replacing the installed helper or sudoers rule. |
| Hold flag read through a symlink by root (OPS-12, new) | Replace the flag with a link to `/etc/shadow`; root's script copies its first bytes into a readable log. | The script snippet still treats a link as "held" but never reads through it, and strips non-printable characters. |
| Request floods (DOS-1) | Exhaust memory or processes with explorer requests. | 64 KiB request bodies, at most 2 explorer `pg_restore` processes, CSV exports stop after 30 minutes. |
| Debugger (DEV-1) | `python run.py` exposed the Werkzeug debugger (code execution). | Listens on 127.0.0.1; debugger only with `FLASK_DEBUG=1`. |
| Disk identity (ID-1..11) | Erase or mount the wrong disk. | See section 1. |

#### The SSH status readout (0.3.0)

The readout is a second network service with no authentication, so it was built to have
nothing to attack beyond "look at the status":

| Risk | What could happen | How it is handled |
|---|---|---|
| A shell or command through SSH | Run programs as the service account. | It is not a shell. Only an interactive session with a terminal gets the view; a command (`ssh … host cmd`) or a session without a terminal gets one plain-text snapshot and the session ends. Nothing is ever executed. Tested with a real SSH client. |
| File transfer | Read or write files (sftp, scp). | The sftp subsystem request is refused, scp is off, and there is no shell for scp to run in. Tested. |
| Port forwarding (`-L`, `-D`, `-R`) | Use headset as a jump host into the network (or to reach the web UI as localhost). | Every channel and listener other than the session is refused (local, remote and Unix-socket forwarding), and agent and X11 forwarding are off. Tested. |
| Escape-sequence injection | A drive name, model string, event message or alert containing terminal control sequences (from an SSD, a dump folder name or an error message) changes the viewer's terminal title, rewrites the screen or worse. | Every string from data goes through one cleaner: control characters (ESC, C1, DEL), bidi/format characters, combining marks and private-use characters are dropped, double-width characters become `?`. The only escape sequences sent are the screen's own cursor moves and 16-color SGR codes. Tested with hostile strings. |
| Floods | Exhaust memory or CPU with connections, sessions or typing. | At most `TERMINAL_MAX_SESSIONS` (8) viewers, counted when a session is opened (so sessions opened at the same moment cannot get past it); extra sessions get one line and are closed; at most 2 sessions per connection and 4 connections per client address; connections beyond 2 × the viewer limit + 4 are closed at once; a connection with no open session (after the login, or after its last session ended) is closed after 60 s; handshakes time out after 10 s; only `LANG`, `LC_ALL` and `LC_CTYPE` are accepted from the client's environment; input beyond 4 KiB in a second (or 1 KiB/s for 2 s) disconnects, and window-change, signal and break requests count as input; window changes are coalesced (one redraw per 0.1 s); a client that stops reading is dropped when 1 MiB is waiting for it in the channel **or in the socket buffer** (a client can advertise a huge SSH window and stop reading at TCP level: reproduced in review at +670 MB server memory in 150 s, now flat); the screen is capped at 300×120. One snapshot is built per refresh for all viewers, in its own thread, and only while someone is watching; the database is never queried per viewer. As a last line, the systemd unit caps the service at `MemoryMax=2G` (`MemoryHigh=1536M`; raised from 1536M/1G so key operations on argon2id slots fit), so a runaway 321Backup is stopped and restarted by systemd instead of the OOM killer taking PostgreSQL. |
| The journal flooded | A client on the network makes the service log thousands of lines (journald then rate-limits the unit and could drop real ERROR events). | asyncssh's own INFO logging (about 15 lines per connection and one per window change) is turned off; per-client warnings (too many connections, input flood, slow client, refused subsystem) are logged at most once a minute per client. |
| Fake text in the event feed | A crafted terminal type ("Blue-1 FAILED, replace now") written into `TERMINAL_CONNECT`. | The terminal type is shown only if it looks like one (`^[A-Za-z0-9._+-]{1,32}$`), else `?`. The drawing layer also cleans every string itself, whatever the caller passed. |
| The log panel filled by the readout itself | Reconnecting in a loop floods the event feed. | `TERMINAL_CONNECT` / `TERMINAL_DISCONNECT` go to syslog every time but into the feed at most once a minute per client. |
| Host key impersonation | Someone answers on port 5322 in headset's place. | The ed25519 host key is created once (`data/ssh_host_key`, mode 0600, repaired if it was readable by others) and kept, so ssh warns if it ever changes. |
| The port is taken, or the readout breaks | 321Backup does not start, or the readout silently stops. | A failure to listen is an ERROR (`TERMINAL_LISTEN_FAILED`) and the rest of the app runs normally; a taken port is tried again for 2 minutes (a gunicorn reload starts the new worker while the old one still holds the port). The server runs in its own thread and event loop and never blocks the web worker. A render error closes only that viewer; the refresh task is restarted if it ever ends (`TERMINAL_REFRESH_FAILED`); if the thread itself stops, `TERMINAL_STOPPED` (ERROR) is logged, a yellow banner shows it (Kuma stays up) and the watchdog starts it again within 5 minutes (`TERMINAL_RESTARTED`). Shutdown waits at most 3 s for all SSH connections together. |

Residual risk: like the web page, anyone who can reach port 5322 sees drive names,
serial numbers, the event feed and alerts. It shows no backup contents. Keep it on the
trusted VLAN (firewall rule in the README), bind it to one address (`TERMINAL_BIND`), or
turn it off (`TERMINAL_SSH_PORT=0`). The SSH protocol code is asyncssh's; keep the
package updated with the app (`pip install -r requirements.txt` in `install.sh`).

Other protections that were already in place: a Host-header allowlist
(`TRUSTED_HOSTS`, against DNS rebinding), state-changing requests must be same-origin
JSON (blocks cross-site attacks from a browser), all subprocesses get argument lists
(never a shell), database names are validated and always quoted.

### Residual risk of having no login

These are accepted consequences of the "no login" decision. Limit who can reach port
5321 (a firewall rule is in the README) to keep them small.

* **Anyone who can reach the page can read your data.** The backup explorer shows the
  structure of every dump and exports any table as CSV. That includes production data
  (for example ticket sales). This is the biggest residual risk.
* Anyone can start a **replace restore** of the test databases (after typing `REPLACE`),
  which kicks testers out. They cannot touch production: 321Backup never connects to it.
* Anyone can **set or release the refresh hold**. A forgotten hold is reported (Kuma
  DOWN after 20 h), and with the new script patch backups continue during a hold.
* Anyone can **initialize a blank USB disk** in the dock, or a foreign one if they
  type its serial number (shown on the dashboard). They cannot erase a registered drive.
* Anyone can **restore an unverifiable drive copy** after typing the drive's name.
  Restores only go to the local test cluster, as a database next to the test copies
  by default, and `globals.sql` from such a copy is never applied. But a forged dump
  restored this way runs its SQL as the local superuser, which can run programs as the
  `postgres` user on headset. Only type the drive name for an SSD you trust.
* **Code execution inside the app runs as your own account** (the service runs as the
  user who installed it). That account can also be used to plant things for root, as
  described for OPS-6. The checks in `install.sh` make that visible, not impossible. A
  dedicated account without sudo rights (`sudo ./install.sh --user backup321`) removes
  most of this risk; see README, Security notes.

---

## 3. Memory and resource soak

The soak test (`tests/soak/soak.py`) runs the app under gunicorn exactly as in
production (`--workers 1 --worker-class gthread`), with simulated drives, a throwaway
PostgreSQL cluster, a dummy Kuma server and a syslog sink. It drives the app hard:
dashboard tabs polling, threads hitting every page, drives pulled and re-inserted
(some while busy), every kind of job, explorer and CSV exports (some cut off), and
settings changes. It samples the worker's memory, open files, threads and child
processes every 3 seconds.

### 10-minute run (previous round, after the leak fixes)

120 s warm-up, 10 minutes of load, about 42,000 page requests. **Passed.**

| | First sample | Idle baseline | Idle end | Highest under load | Trend |
|---|---|---|---|---|---|
| Memory (RSS) | 64.5 MiB | 77.0 MiB | 80.0 MiB | 80.0 MiB | +0.30 MiB per minute |
| Open files | 17 | 25 | 25 | 34 | flat |
| Threads | 5 | 11 | 11 | 12 | flat |

No leftover child processes, zombies, mounted drives, open syslog connections,
ResourceWarnings, tracebacks or HTTP 5xx errors. One real leak was found and fixed in
that round (a syslog socket left open when the settings changed).

### 2-minute run (this round, after the 0.2.1 changes)

`./venv/bin/python tests/soak/soak.py --minutes 2`: 90 s warm-up, 2 minutes of load,
about 24,700 requests, 34 jobs. **Passed** ("no leak found").

| | First sample | Idle baseline | Idle end | Highest under load | Trend |
|---|---|---|---|---|---|
| Memory (RSS) | 64.6 MiB | 75.7 MiB | 77.3 MiB | 77.5 MiB | +0.26 MiB per minute |
| Open files | 17 | 24 | 24 | 33 | flat (-0.36 per minute) |
| Threads | 6 | 12 | 12 | 13 | flat |

No leftover child processes, zombies or mounted drives, no ResourceWarnings,
tracebacks or HTTP errors. Syslog: 280 UDP and 109 TCP lines received over 14 TCP
connections, none left open. One more idle thread than before (12 instead of 11) is
the new syslog sender thread. The trim check deleted all 238 old job-log lines.
A 2-minute run is short: it shows nothing broke, not that there is no slow leak.

### 3-minute run with the SSH status readout (0.3.0, after the review fixes)

`./venv/bin/python tests/soak/soak.py --minutes 3`: the same load plus SMART reads, 4
SSH viewers held for the whole run (resizing, pressing `w`/`p`, 9.1 MB received) and 3
workers connecting and disconnecting in every way (quit, dropped, `kill -9`, stopped
client, TCP reset, half handshake, exec, no PTY, sftp, login without a session: 169
connections), refresh every second. About 33,500 requests. **Passed.**

| | First sample | Idle baseline | Idle end | Highest under load | Trend |
|---|---|---|---|---|---|
| Memory (RSS) | 81.6 MiB | 98.9 MiB | 101.1 MiB | 101.1 MiB | +0.62 MiB per minute (3 minutes: still warming up) |
| Open files | 21 | 29 | 29 | 44 | flat |
| Threads | 8 | 17 | 18 | 18 | flat |
| SSH connections | – | 0 | 0 | 7 | – |

0 SSH client errors, 0 ResourceWarnings, no tracebacks, no HTTP 5xx, no zombies or
mounted drives. SIGTERM to the gunicorn master: the viewers got the goodbye line after
0.77 s and the service exited after 1.27 s (6.0–6.3 s before the fix, when a lingering
connection held the shutdown for 5 s and the scheduler logged ERROR tracebacks
meanwhile). After `kill -HUP` (gunicorn reload) the new worker got the SSH port back
(before the fix it stayed off until the next restart). The readout costs about 20 MiB
(asyncssh and cryptography) and 4 threads.

### What the numbers mean

Open files, threads and processes stay flat: nothing leaks there. Memory still grows
slowly under heavy load (about 0.2 to 0.3 MiB per minute), and the growth slows down
within a run. Python's own objects explain almost none of it; about 40% is SQLite's
page cache (capped at about 2 MiB per connection) and the rest is most likely memory
fragmentation in the C library. headset has 4 GB of RAM and the app uses about 80 MiB,
so even an unlikely steady growth of 0.3 MiB/min under constant load would take days to
matter, and real load is far lighter than the soak. A multi-hour soak
(`./venv/bin/python tests/soak/soak.py --minutes 180`) is still needed to prove memory
levels off completely; it has not been run.

---

## 4. Devil's-advocate scenarios

Every scenario below was tried in tests (simulated drives and a real PostgreSQL 16
cluster), with a kill -9 of the real gunicorn worker, or reviewed in the code where
marked *(code review)*. "Kuma DOWN" means Uptime Kuma turns red with the reason.

### Drives and the dock

| Scenario | What happens now | User-visible warning | Recovery |
|---|---|---|---|
| A random USB stick or disk is plugged in | Listed as *blank* or *foreign*; never mounted or written | Shown in the dock panel | None needed |
| A disk with another 321Backup installation's marker | Listed as *unregistered*; not used | `DRIVE_ADOPTABLE`, dock panel | **Adopt…** (type the name twice), or erase it |
| A `dd` clone of a drive next to the original | Neither is used | `DRIVE_DUPLICATE`, red banner, Kuma DOWN | Remove one |
| A drive's marker copied onto another SSD | Listed as *identity conflict*; never used or initialized | `DRIVE_IDENTITY_CONFLICT`, banner | Remove it, or confirm it if it really is that drive (typed name) |
| A disk swapped while an Initialize job waits in the queue | Nothing erased: the job re-checks serial, size, path and filesystem | Job fails with the difference | Start Initialize again |
| A crafted SSD with symbolic links in its folders | Refused; nothing outside the drive is touched | Sync/scrub fails with the reason | Re-initialize the SSD |
| Drive pulled before mount, mid-copy, during fsync, remount, verify, prune, finalize, marker write | Job fails; no prune hold; the drive is flagged | `DRIVE_REMOVED_UNSAFELY` + `DRIVE_REMOVED_DURING_JOB`, "Put Blue-1 back in the dock to repair it", red banner, Kuma DOWN | Put it back: repair job (fsck if needed, re-verify), then sync |
| Drive pulled exactly during the verify remount | Same as above (previously a `KeyError`, OPS-7) | Same | Same |
| A drive that was mounted when the app crashed | Unmounted at start-up, checked with `e2fsck -p` before next use | `DRIVE_UNMOUNTED_AT_START` | Automatic |
| `e2fsck -p` cannot fix the filesystem | Drive not used | `DRIVE_FSCK_FAILED`, banner, Kuma DOWN | Manual `e2fsck` (OPERATIONS.md), then **Check & repair filesystem** |
| A slow `e2fsck`, mount or umount (minutes) | Pages, health and the dock poll keep answering (OPS-4); the drive shows busy | None needed | Automatic |
| A disk labelled `321B-*` with an unreadable marker | Listed as *unrecognized*; there is no repair button for it | `DRIVE_UNRECOGNIZED` | Check it by hand (OPERATIONS.md) before erasing (OPS-9 doc fix) |

### Copies on the SSDs

| Scenario | What happens now | User-visible warning | Recovery |
|---|---|---|---|
| A file on an SSD changes (bit rot) | Scrub marks the night *corrupt* and keeps it; next sync re-copies it while headset has it | `NIGHT_CORRUPT`, Kuma DOWN | Automatic re-copy |
| A read error during a scrub or restore | Nothing is marked corrupt | Job fails: "could not be read … The copy was not marked bad" | Re-seat the drive or use another bay |
| A copy fails its read-back check | Copy discarded; automatic syncs stop pruning that drive | `NIGHT_VERIFY_FAILED`, *Pruning paused* | Check cable/bay, run **Sync** by hand |
| The drive fills up during a copy (ENOSPC) | Copy removed; **no** prune hold (OPS-8) | "Blue-1 is full: …", `SYNC_NO_SPACE`, Kuma DOWN | Next sync plans with the real free space |
| Rename error (or crash) while replacing a bad copy | The old copy is moved aside first and put back; a verified copy left unfinished is re-verified and put in place (DL-7) | `NIGHT_RECOVERED` when promoted | Automatic |
| App killed (kill -9) mid-copy, during fsync, remount, verify, manifest write, rename, DB commit, marker write | Interrupted job marked failed; drive repaired and synced; contents byte-identical to headset afterwards | `JOB_INTERRUPTED`, `DRIVE_UNMOUNTED_AT_START` | Automatic |
| App killed or drive pulled **during a prune** | The repair job finishes deleting that night instead of marking it corrupt; a bad copy older than every good night is deleted before any good night (OPS-1) | `NIGHT_PRUNED` ("finished deleting") | Automatic (previously: a good night lost and Kuma DOWN for ~19 days) |
| Forged night folder planted on an off-site SSD | Adopted as *adopted*; stays untrusted after scrubs; restore refused unless you type the drive name; its `globals.sql` never applied (DL-3) | Restore page asks for the drive name; `RESTORE_UNTRUSTED_COPY` | Don't confirm unless you trust the SSD |
| App database lost (install id kept) | Drives re-registered from their markers; nights adopted, not wiped. Nights headset still has restore normally; older ones need the typed drive name | `DRIVE_ADOPTED` | Automatic, plus typed confirmation for old nights |

### Nights on headset

| Scenario | What happens now | User-visible warning | Recovery |
|---|---|---|---|
| A dump truncated (disk full, killed pg_dump) | Night *invalid* (always read end to end at the source, even with `FULL_READ_VERIFY` off: DL-6); never copied | `NIGHT_INVALID`, Kuma DOWN | Fix the 02:00 run; the next good night is copied |
| Dumps made with `pg_dump -s` (schema only) | Night *invalid* ("no table data"); a verify restore with empty tables **fails** (DL-4) | `NIGHT_INVALID`, Kuma DOWN | Fix the script |
| A dump much smaller than the previous night's | Copied, but reported | `NIGHT_SHRUNK` WARNING | Check the 02:00 run |
| Night re-dumped by hand under the same date after it was copied | Drive copies keep the earlier dump and stay restorable; the sync does not replace them (DL-1) | `NIGHT_CHANGED_ON_HEADSET` | None needed |
| That re-dump dies half way (truncated) | headset's night goes *invalid*; the good drive copy still restores (DL-1) | `NIGHT_INVALID` | Restore from the SSD |
| A night is deleted from headset during a copy | Not blamed on the drive (no prune hold) | `NIGHT_COPY_FAILED` with the reason | Automatic |
| A night folder dated in the future (wrong clock) | Ignored | `NIGHT_FUTURE` | Fix the clock |
| The 02:00 refresh fails, does not run, or never finishes | Reported from 03:15 (not while held on purpose) | `REFRESH_PROBLEM`, Kuma DOWN | See the refresh log |
| logrotate re-creates the refresh log without the ACL | Nights show *unknown*; the warning names the cause (OPS-13) | Banner "cannot read the refresh log … logrotate", Kuma DOWN | Re-run `sudo ./install.sh` and add the printed line to the logrotate rule |

### Restores and the hold

| Scenario | What happens now | User-visible warning | Recovery |
|---|---|---|---|
| Replace restore of an **invalid** headset night | Refused unless you type the night's date; then the dump is read in full first and the live DB is untouched if it is damaged (DL-2) | 409 on the Restore page with the reason | Pick another night or source |
| Replace restore where `pg_restore` fails half way | The original database is renamed aside first and put back; job **fails** (DL-2) | Job log: "the original … was put back unchanged" | Use suffix mode to inspect |
| A leftover `<db>_321old` from a crashed replace | Next replace refuses; nothing dropped | Job error names it | Rename it back by hand (OPERATIONS.md) |
| A second suffix restore of the same night | Restored as `<db>_rYYYYMMDD_2`; the first, with your work in it, is kept (DL-8) | Job log line | Drop the extra databases when done |
| Restore of a headset night 321Backup never checked | Checked first, then restored | Job log | Automatic |
| Restore with hold of a night that does not exist or is refused | Fails before the hold is set; hold stays off (DL-5) | Job error | None needed |
| A hold that was already on when a restore fails | Left on (never released by someone else's failure) | Hold banner | Release by hand |
| Hold set for days during a recovery | With the new script patch, dumps and copies continue every night; only the test refresh is skipped (DL-5) | Hold banner; Kuma DOWN after 20 h | Release the hold when done |
| The hold flag replaced by a symlink to a secret file | Still treated as held; never read through (OPS-12) | Hold banner | Delete the link |
| Replace restore or verify near 02:00 | Refused / postponed until the refresh is done | Job message | Wait or use suffix |
| `FULL_READ_VERIFY` switched off over the web | Refused: it is `.env`-only now (DL-6) | `SETTINGS_REFUSED` | — |
| `FULL_READ_VERIFY=false` in `.env` | Copies and scrubs skip the full read; the source check still does it | Banner "full-read verify is off" | Remove it from `.env` |

### Monitoring and service

| Scenario | What happens now | User-visible warning | Recovery |
|---|---|---|---|
| Syslog server down or not answering (TCP) | Lines queue (up to 2000) and are sent by one background thread; jobs, pages and polls are never slowed (OPS-2) | Banner "syslog unreachable since …" (not DOWN); the event feed stays complete | Fix the syslog server |
| Kuma answers slowly or drips its response | Each push gives up after 10 s; while up to 2 abandoned requests hang, pushes are skipped (OPS-3) | Kuma itself goes DOWN (no heartbeat) | Fix Kuma or the proxy |
| Job worker or scheduler thread dies | Watchdog restarts it within a minute | `WATCHDOG_*`, Kuma DOWN push | Automatic |
| A job hangs for hours | Reported after `JOB_STUCK_HOURS` | `JOB_STUCK`, banner, Kuma DOWN | Cancel it or restart the service |
| The service is down at 03:30 | Daily sync runs ~90 s after start | `DAILY_SYNC_CATCHUP` | Automatic |
| `sudo ./install.sh` during a restore | Refused while a job runs or is queued (OPS-11) | install.sh message | Wait, or `--force` |
| `install.sh` or `deploy/` changed by someone | Refused if it differs from git or belongs to another user (group/other write permission is removed automatically); helper/sudoers changes are shown and confirmed (OPS-6) | install.sh message and diff | Review with `git diff` |
| `.env` value with an inline comment | Refused, default used (OPS-5) | Banner "invalid settings in .env" | Put the comment on its own line |
| Refresh script checks a different hold path | Holds would do nothing | Red banner, Kuma DOWN | Make both paths the same |
| `LOCAL_PG_USER` missing from `.env` | Connects as the service user's own name (OPS-10) | None | — |

---

## 5. Remaining limitations, and what to test at headset

### Known limitations (accepted or not yet done)

* **No login** (by design). See the residual risks in section 2, above all that
  anyone who can reach the page can export production data as CSV.
* **Verify and recovery restores run as the PostgreSQL superuser** on the local test
  cluster. Running them as a lesser role was not done (needs ownership mapping).
* **No job timeout that cancels a job.** A hung job is reported (`JOB_STUCK`) but must
  be cancelled by hand.
* **Replace restores briefly need disk space for two copies** of each database (the
  old one is kept until the new one succeeded). If space is short, the restore fails
  and the original is put back.
* **Copies made before 0.2.1** have no recorded origin. They are restorable whenever
  their checksums match headset's (the normal case); a copy of a night that headset
  has since rewritten needs the typed drive name once.
* **The dock poll still holds the drive lock while it probes an unknown `321B-` disk**
  (`debugfs`). Pages no longer wait for it, but a job that wants to mount a drive at
  that moment waits for the probe.
* **Syslog lines are dropped** when the server is down long enough to fill the
  2000-line queue. The event feed and job logs in 321Backup stay complete.
* **Kuma pushes from the job worker can still take up to 10 s** per finished job when
  Kuma is slow (bounded, not unlimited).
* **A night that shrinks a lot is only a warning**, because data really can be deleted.
* **No device-level repair button** for an *unrecognized* disk; the manual steps are
  in OPERATIONS.md.
* **The service account can still commit changes** to `install.sh` / `deploy/` in its
  own git checkout. The diff-and-confirm step in `install.sh` is what makes that
  visible; read it before answering yes, or use a dedicated account.
* **The SSH status readout has no login** (like the web page) and is on by default on
  port 5322. It is read-only, but shows drive names, serials and the event feed to anyone
  who can reach the port.
* **Memory**: slow growth under heavy load is not proven to level off (section 3).
* Not done from the earlier audit: an exclusive hold on the disk from the final check
  to `mkfs` in the helper (ID-8, low).

### What must be tested on the real hardware at headset

None of the following can run in the development container (no real disks, no root
`lsblk`, no systemd). Please try them once, in this order, before relying on 321Backup:

1. **`sudo ./install.sh`** from your checkout: the safety checks (it should say the
   files match git), the sudoers rule (`sudo -n -l /usr/local/sbin/321backup-helper`
   as the service user), the PostgreSQL 17 role, the read ACLs, and the logrotate
   check for `/var/log/pg-refresh.log`. Then run it again while a sync is running: it
   must refuse.
2. **The `.env` as systemd reads it**: `systemctl show 321backup -p Environment` and
   check there is no "invalid settings in .env" banner.
3. **The dock**: put the Blackmagic dock's SSDs in and check the dashboard lists
   each one with the right serial and bay. Set the dock pin in
   `/etc/321backup/helper.conf` (`ls -l /dev/disk/by-path`) and run
   `sudo /usr/local/sbin/321backup-helper check-pin /dev/sdX` for one bay.
4. **Initialize a spare SSD**, then plug in a USB stick that is not in the dock: it
   must be listed and ignored (and refused by the helper if you try).
5. **The real helper verbs on real disks**: `probe` (debugfs reads the marker without
   mounting), `mount` (lands at `/mnt/321backup/<uuid>` with `nosuid,nodev,noexec`),
   `umount`, and `fsck` after pulling a drive mid-sync (reinsert: the repair job runs
   `e2fsck -p` and re-verifies).
5b. **SMART through the dock** (0.3.0): `sudo /usr/local/sbin/321backup-helper smart /dev/sdX | head -c 400`
   prints JSON with `"ata_smart_attributes"` for each bay; press **Read SMART now** on a
   drive page and compare with `sudo smartctl -a -d sat /dev/sdX`; run **Run short
   self-test** once (about 2 min) and check *Last self-test*. Start it once more and pull
   the drive during the test, put it back and press **Read SMART now**: *Last self-test*
   should say it was aborted or interrupted, with no `SMART_SELFTEST_FAILED` error (if
   it does show a failure, report it: smartctl then marks an interrupted test as failed
   on this bridge). Then pull an idle (SAFE TO
   REMOVE) drive and put it back: note whether POR_Recovery_Count (235) rises — if it
   does on every pull, the INFO `SMART_POWER_LOSS` events are expected and harmless.
   **Does each bay have its own USB bridge?** `lsusb -t` with all four SSDs in: four
   separate `uas`/`usb-storage` devices behind a hub = one bridge per bay; one device
   with several LUNs (`ls /dev/disk/by-path` shows `…-lun-1`, `-lun-2`) = one shared
   bridge. Automatic SMART reads already wait while any drive in the dock has a job;
   with a shared bridge, also avoid **Read SMART now** on one drive while another is
   copying. Then check the time limits once: `time sudo /usr/local/sbin/321backup-helper
   smart /dev/sdX >/dev/null` should take a second or two.
5c. **SSH status readout** (0.3.0): `ssh -p 5322 status@headset` from Windows Terminal and
   from PuTTY (UTF-8, then once as `ascii@headset`). Check the four bays match the
   physical bays left-to-right/top-to-bottom: the dashboard shows each drive's bay name
   (`usb 2-1.3` = bay 3 when the bays are ports 1–4 of one hub; otherwise the bay names
   are sorted — note the mapping), and pulling the drive in bay 1 must not move the
   others. Check that SAFE TO REMOVE turns into DO NOT REMOVE during a sync, also after
   pressing `p` (only the log pauses), and that resizing the window redraws. With
   `ssh -p 5322 -L 8080:localhost:5321 status@headset` open, `curl http://localhost:8080/`
   on your computer must fail ("channel … open failed" in the ssh window), and
   `sftp -P 5322 status@headset` must fail. Finally `systemctl show 321backup -p
   MemoryMax -p MemoryHigh` shows the memory cap, and `journalctl -u 321backup` has no
   asyncssh lines per connection.
6. **ext4 space**: after a first full sync, compare the drive page's free space with
   `df -B1 /mnt/321backup/<uuid>` while it is mounted (the reserved-blocks setting and
   `statvfs` on the real filesystem).
7. **A full sync of a real night** (size and time), then a **scrub**, then **Run
   verify restore now** on PostgreSQL 17 with the real databases (time and memory with
   4 GB RAM, `RESTORE_JOBS=2`).
8. **The refresh-script patch**: apply the new hold snippet (after the dumps, before
   the drop/restore), run the dry check in docs/SCRIPT_PATCH.md outside working hours,
   and confirm the night folder is written and the test databases are untouched.
9. **A replace recovery** of one small database, to see the `<db>_321old` swap and the
   disk space it needs on headset.
10. **Syslog and Kuma** with the real servers: **Settings → Test** for both; stop the
    syslog server briefly and check the banner appears and jobs are not slowed.
11. **A multi-hour soak** if you want proof that memory levels off:
    `./venv/bin/python tests/soak/soak.py --minutes 180` (on a test machine, not during
    working hours on headset).
