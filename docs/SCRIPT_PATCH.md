# Patch for `/usr/local/bin/refresh-test-db.sh`

321Backup only reads what the 02:00 refresh writes. Two small additions to the
script make it work much better. Both are optional: 321Backup still works without
them, and the table at the end says what you lose without each one.

Make the edit as root on **headset**. Keep a copy of the original first:

```bash
sudo cp -a /usr/local/bin/refresh-test-db.sh /usr/local/bin/refresh-test-db.sh.pre-321backup
sudoedit /usr/local/bin/refresh-test-db.sh
```

The snippets use the script's own `log` function and `$DIR` variable (the night
folder, `/home/pgbackups/YYYY-MM-DD`). If your copy names them differently, change
the snippets to match.


> **Full modified script:** [`deploy/refresh-test-db.sh`](../deploy/refresh-test-db.sh) is the
> 2026-09-28 script with both additions already applied. **`sudo ./install.sh` installs it**
> (README install step 9): it shows the diff against the installed script, asks, keeps the old one as
> `refresh-test-db.sh.pre-321backup`, and sets `HOLD=` from `HOLD_FLAG_PATH` in `.env`.
> Use `--skip-refresh-script` to keep your own script and apply §1 and §2 by hand.
> To install it by hand instead:
>
> ```bash
> sudo cp -a /usr/local/bin/refresh-test-db.sh /usr/local/bin/refresh-test-db.sh.pre-321backup
> sudo install -o root -g root -m 0755 ~/321Backup/deploy/refresh-test-db.sh /usr/local/bin/refresh-test-db.sh
> sudo bash -n /usr/local/bin/refresh-test-db.sh && echo "syntax OK"
> ```
>
> One difference from the snippet in §1: in the full script a hold skips only the
> drop/restore of the test databases. The 12-day prune and the `=== refresh done` line
> still run, so `/home/pgbackups` keeps rotating during a long recovery. A re-run on the
> same day also deletes the old `SHA256SUMS` first.

---

## 1. Hold flag: put it after the dumps (and after §2), before the test databases are dropped

```bash
# 321Backup hold flag: a recovery is in progress. Tonight's dumps above are KEPT (they are
# tonight's backup); only the drop/restore of the test databases below is skipped.
HOLD=/var/lib/321backup/hold-refresh
if [ -e "$HOLD" ] || [ -L "$HOLD" ]; then
  reason=""
  # Read the reason only from a plain file, never through a symbolic link.
  if [ -f "$HOLD" ] && [ ! -L "$HOLD" ]; then
    reason=$(head -c 200 -- "$HOLD" | tr -cd '[:print:]')
  fi
  log "321Backup HOLD (${reason:-no reason given}): dumps written, test databases NOT refreshed"
  log "=== refresh done"
  exit 0
fi
```

**Why it matters.** A recovery restore (Restore page, mode *replace*, or *suffix*
when people then work in the restored copies) can take hours or days to finish and
check. Each night at 02:00 the script drops and re-creates the test databases.
Without the hold, that run destroys a recovery that is still in progress. With
**Hold the 02:00 refresh** ticked, 321Backup writes the flag file (one line: the
reason and `[since <UTC time>Z]`) once the night to restore has been opened and
verified, before it changes any database. The flag stays until someone clicks
**Release hold**, which you can do from the dashboard or the Restore page.

**Where it goes.** After the `for ... pg_dump ... done` loop **and** after the
checksum snippet of §2, and **before** the first line that drops or restores a test
database. That way a held night still dumps production and writes the night folder:
**backups continue during a recovery**, however long it takes. Only the refresh of
the test copies is skipped. If your script logs its end with a different line than
`=== refresh done`, use that line in the snippet (321Backup reads it to see that the
night finished).

If you applied an earlier version of this snippet (an `exit 0` before
`=== refresh start`), move it: in that position a hold also stopped the production
dump, so no backup was made for as long as the hold was set.

The `[ -L ... ]` test and the `[ -f ... ] && [ ! -L ... ]` guard matter: the flag
folder belongs to the service user, and the script runs as root. A symbolic link
planted at that path still counts as "held", but the script never reads through it
(otherwise root would copy the first bytes of any file into the log). `tr` keeps the
log line to printable characters.

**How 321Backup behaves:**
* A held night has a normal folder and `=== refresh start` / `=== refresh done` in the
  log. It is checked and copied to the SSDs like any other night.
* While the hold is set, the dashboard and `GET /api/hold` show it (`on`, `reason`,
  `since`). The weekly verify restore in `VERIFY_MODE=replace` is skipped, so it
  cannot overwrite the recovery either. Side-by-side verify still runs.
* A hold older than 20 hours turns Uptime Kuma DOWN, so a forgotten hold is noticed.
* A restore that fails before it changed any database releases the hold it set
  itself (a hold that was already on is left alone).
* `hold_status().script_patched` is true only when the script contains the flag
  path. If it is false, 321Backup logs a warning on every held restore saying that
  the 02:00 refresh **will still run**. If the script checks a different hold path
  than `HOLD_FLAG_PATH`, the dashboard shows a red banner and Kuma is DOWN.
* The flag lives in `/var/lib/321backup/`, outside the service user's home folder,
  so the script (running as root) always finds it at the same path. The folder is
  owned by the service user and the flag is written mode 0644. If you change
  `HOLD_FLAG_PATH` in `.env`, change `HOLD=` in this snippet to match.

**Without this patch:** the hold checkbox only writes a file that nothing reads.
The next 02:00 run replaces the test databases. A *suffix* restore
(`<db>_rYYYYMMDD`) survives, because the script only drops the original names. A
*replace* restore does not survive.

---

## 2. Checksums: put it after the dump loop

Put this after the `for ... pg_dump ... done` loop that writes `<db>.dump`, once
`globals.sql` is also written, before the hold check of §1 and before the
`=== refresh done` log line:

```bash
# 321Backup: checksums of every file in the night folder, written at dump time,
# so every later copy can be checked against them.
(
  cd "$DIR" || exit 1
  files=()
  for f in *; do
    [[ -f "$f" && ! -L "$f" && "$f" != SHA256SUMS* ]] && files+=("$f")
  done
  sha256sum -- "${files[@]}" > SHA256SUMS.tmp && mv SHA256SUMS.tmp SHA256SUMS
)
```

It must be the **last thing the script writes into `$DIR`**. 321Backup checks that
`SHA256SUMS` lists exactly the regular files in the folder (dotfiles excepted):
a file added after the sums, or one left out of them, makes the night *invalid*
(`extra:` / `missing:` problems) and it is not copied. That is why the snippet
hashes every file rather than only `*.dump` and `globals.sql`.

**Why it matters.** These checksums are made seconds after `pg_dump` closed each
file, on the machine that wrote it. They are the reference for the whole chain:
headset folder, then SSD copy, then the SSD weeks later (scrub), then restore.
The script writes `SHA256SUMS.tmp` first and renames it, so a crash never leaves a
half-written `SHA256SUMS`. The `--` and the `cd` keep file names safe.

**How 321Backup behaves:**
* With the patch, 321Backup checks every night against the script's sums
  (`sums_origin=script`). A dump that is damaged on headset's disk after 02:00 is
  caught *before* it is copied to an SSD. Recovery restores from headset also check
  against these sums before they run `pg_restore`.
* Without the patch, 321Backup works out the sums itself the first time it sees a
  finished night (`sums_origin=app`). It keeps them in its own catalog, because it
  never writes into `/home/pgbackups`. Everything still works. The difference is that
  the sums only show the files as they were when 321Backup first read them, not as
  `pg_dump` wrote them. A recovery restore from a headset night that 321Backup never
  checked runs **without** checksum verification, and the job log says so in a
  warning.

---

## 3. Check the edited script

```bash
sudo bash -n /usr/local/bin/refresh-test-db.sh && echo "syntax OK"
grep -n 'hold-refresh\|SHA256SUMS' /usr/local/bin/refresh-test-db.sh
```

`bash -n` parses the script without running it. If it reports an error, put the
backup back with `sudo cp -a /usr/local/bin/refresh-test-db.sh.pre-321backup /usr/local/bin/refresh-test-db.sh`.

Dry check of the hold: with the hold set, a run of the script makes tonight's dumps
but leaves the test databases alone. Only do this outside working hours, because it
dumps production like the 02:00 run does:

```bash
# as the user 321Backup runs as (install.sh created /var/lib/321backup for it)
echo "manual test [since $(date -u +%FT%TZ)]" > /var/lib/321backup/hold-refresh
sudo /usr/local/bin/refresh-test-db.sh; tail -3 /var/log/pg-refresh.log   # expect "321Backup HOLD ..."
rm /var/lib/321backup/hold-refresh
```

Note that this run writes today's night folder again. That is harmless: 321Backup
keeps the earlier checksums of a rewritten night, so copies already on an SSD stay
restorable (it logs `NIGHT_CHANGED_ON_HEADSET`).

Once the script is patched, the Restore page stops showing the "script not patched"
warning.

## Summary

| Addition | Without it |
|---|---|
| Hold flag check | "Hold the 02:00 refresh" has no effect. A *replace* recovery is overwritten at 02:00. (With the check in place, backups still run every night during a hold.) |
| `SHA256SUMS` | 321Backup computes the sums itself when it first sees a night, so the chain starts there instead of at `pg_dump`. Restores from unchecked headset nights are not verified. |
