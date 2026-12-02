# 321Backup operations

This guide covers day-to-day use on **headset**. For installation, settings and the
recovery runbook, see the [README](../README.md).

## Daily operation

The normal day needs no clicks:

| Time (headset local) | What happens |
|---|---|
| 02:00 | `refresh-test-db.sh` dumps the databases to `/home/pgbackups/YYYY-MM-DD/` and rebuilds the test copies. |
| 03:30 | **Daily sync.** The source catalog is checked, then every 321Backup SSD in the dock gets the new night(s). A **scrub** is queued for any drive that has not been re-checked for 30 days. |
| every 10 s | The dock is polled. A drive that is plugged in is synced after 30 s. |
| every 5 min | Health is pushed to Uptime Kuma. |
| Sunday 23:00 | **Weekly verify restore** of the newest SSD copy, compared with the test databases. |

Check the **dashboard** once a day. Look at the health line, the "Last 02:00 refresh"
tile, the last sync of each drive, and the event feed. Each job's full log is under
**Jobs**, and the same lines go to syslog with the tag `321backup`.

Jobs run **one at a time**. A job queued behind a long copy waits; it is not stuck.

## Swapping drives (grab-and-go)

1. Look at the dashboard dock panel. A drive whose badge says **safe to remove** is
   not mounted and no job is using or waiting for it. Pull it at any time.
2. If a drive is **busy** (sync, scrub or restore running), wait, or cancel the job
   on its job page. The drive is unmounted as soon as the job stops. **Eject** on
   the drive's row unmounts a drive that was left mounted, for example by hand.
3. Plug in the drive coming back from off-site. After 30 s it is synced
   automatically (`SYNC_ON_INSERT`), so it catches up on every night it missed that
   is still on headset, newest first.
4. Pulling a drive in the middle of a copy is safe for the other nights. The
   unfinished `*.partial` folder is deleted on the next sync, and the job is
   marked failed.

New SSD: plug it in. It shows as **blank** in the dock panel; click **Initialize…**,
give it a name (1–12 characters, written on its label too) and type the name again.
An SSD that holds other data shows as **foreign**. To erase it you must also type its
serial number (or its device path), so you cannot erase the wrong disk by accident.
The initialize job checks again, just before it erases anything, that the device is
still the one you confirmed (serial, size, filesystem). If you swapped disks while the
job was waiting in the queue, it refuses and erases nothing.

Retiring a drive: unplug it, then use **Forget** on its page. This removes only its
records; the SSD itself is untouched.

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
| ok | Copied and verified (the *verified* time shows the last check; empty means adopted from a drive's manifest and not yet re-checked on this system). |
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
recovery. Release it when the recovery is finished, or every night stays stale.

## Uptime Kuma

The monitor shows the same health as the dashboard. A **DOWN** message names its
reason(s). The most common ones, and what clears them:

| Message | Clears when |
|---|---|
| `newest source night … refresh failed` / `invalid` | The next 02:00 run succeeds (see `/var/log/pg-refresh.log`). |
| `last daily sync failed (Blue-1)` | That drive syncs fine again: plug it back in, or press **Sync**. |
| `corrupt copy: Blue-1 2026-11-30` | A sync replaces the copy (while headset still has the night), or 7 days after it was found if it cannot be replaced. |
| `last scrub failed (Blue-1)` | A later sync or scrub of that drive succeeds. |
| `last verify restore failed` | The next verify restore passes (run one from the **Verify** page). |
| `no drive received a night for N h` | An SSD is docked and synced. |

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Every night shows log **unknown** and nothing is copied | backup321 cannot read `/var/log/pg-refresh.log` (or the path is wrong) | `sudo setfacl -m u:backup321:r /var/log/pg-refresh.log`; check **Settings → Refresh log**; re-run `sudo ./install.sh` to re-check. If logrotate re-creates the file, add the ACL there too (or use `create 0644`). |
| No nights at all on the Nights page | backup321 cannot read `/home/pgbackups`, or `SOURCE_ROOT` is wrong | `sudo setfacl -R -m u:backup321:rX /home/pgbackups && sudo setfacl -R -d -m u:backup321:rX /home/pgbackups` |
| A night is **invalid**: `SHA256SUMS: extra: …` | The refresh script wrote a file after its checksum step, or hashes only some files | Make the checksum step hash every file and run last (docs/SCRIPT_PATCH.md §2). |
| A night is **invalid**: `pg_restore -l failed` / `unreadable` | The dump is truncated (disk full during `pg_dump`, killed job) | Check the refresh log and free space on headset. That night cannot be copied; the next good night will be. |
| Sync fails: `newest night … does not fit` | The SSD is too small for one night plus the 10% reserve | Use a bigger SSD, or lower **Free-space reserve** carefully. |
| Sync log: `pruning is paused …` | An earlier copy to this drive failed verification | Check the drive, cable and dock bay (move it to another bay), then run **Sync** by hand. |
| Sync fails: `could not remount … the copy is discarded` | Something keeps the drive's filesystem busy (a shell `cd`'d into `/mnt/321backup/…`, an indexer) | `sudo fuser -vm /mnt/321backup/*` to find it, close it, run **Sync** again. |
| Sync waits, then fails: `still being read by the backup explorer` | A long CSV export from that drive was still streaming | Let the export finish (or close its tab), then sync again. |
| Drive shows **unrecognized** | A `321B-*` filesystem without a readable marker (another 321Backup install, or a damaged marker) | Its data cannot be identified. If it is expendable: **Initialize…** with the serial confirmation. |
| A drive appears twice / **DRIVE_DUPLICATE** event | A byte-for-byte clone of a docked drive | Remove the clone, or re-initialize it. |
| Mount errors / `sudo: a password is required` | Helper or sudoers not installed, or the unit has `NoNewPrivileges` | Re-run `sudo ./install.sh`; do not add sandboxing options to the unit. |
| Weekly verify **skipped**: `no SSD in the dock` | No SSD was docked on Sunday at 23:00 | Dock a synced SSD and press **Run verify restore now** on the Verify page. |
| Weekly verify **skipped**: `newest night … h old` | The docked SSD has not received last night's dump | Sync it first, then run the verify. |
| Verify / replace restore refused near 02:00 | Restores never overlap the 02:00 refresh (01:45 until its `=== refresh done`) | Wait until the refresh is done, or use *suffix* mode. |
| Verify **failed**: `role … does not exist` | `globals.sql` was not applied and a role is missing locally | The verify applies globals when needed; check the log for the first error. |
| Restore fails: `LOCAL_PG_HOST … is not local` | The setting points at another server | Restores only ever go to the local cluster: empty (socket), a socket folder, or localhost. |
| Hold cannot be set or released: `does not look like a hold flag` | `HOLD_FLAG_PATH` points at an existing file that is not a hold flag | Point the setting back at `/var/lib/321backup/hold-refresh`. 321Backup never overwrites or deletes other files. |
| Pages return `Untrusted Host header` | The browser uses a name or IP address that is not in `TRUSTED_HOSTS` | Add it to `TRUSTED_HOSTS` in `/opt/321Backup/.env`, then `sudo systemctl restart 321backup`. |
| Kuma never changes | Wrong push URL, or Kuma unreachable from headset | **Settings → Uptime Kuma → Test** shows the exact error. |
| Nothing in syslog | Wrong host, port or protocol, or a firewall | **Settings → Syslog → Test**; try `rfc3164` if the lines arrive garbled. |
| Jobs stuck in **queued** after a restart | Not possible: jobs left over from a previous run are marked *failed (interrupted by an app restart)* at start-up | Start them again. A cut-off copy is cleaned up by the next sync. |

## Service management

```bash
sudo systemctl status 321backup
sudo journalctl -u 321backup -f                 # app log
journalctl -t 321backup-helper                  # privileged mount/umount/init actions
sudo systemctl restart 321backup                # after editing .env
cd /opt/321Backup && sudo git pull && sudo ./install.sh   # update
```

The app database is `/var/lib/321backup/321backup.db` (SQLite). Back it up with
`sqlite3 /var/lib/321backup/321backup.db ".backup /somewhere/321backup.db"`. It holds
settings and history only. Losing it loses no backups: every SSD carries its own
manifests, and is adopted again when it is plugged in.
