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

---

## 1. Hold flag: put it before the `=== refresh start` log line

```bash
# 321Backup hold flag: a recovery restore is in progress, so do not overwrite the test databases.
if [ -e /var/lib/321backup/hold-refresh ]; then
  log "=== refresh HELD by 321Backup ($(head -c 200 /var/lib/321backup/hold-refresh)) — skipping"
  exit 0
fi
```

**Why it matters.** A recovery restore (Restore page, mode *replace*, or *suffix*
when people then work in the restored copies) can take hours to finish and check.
Each night at 02:00 the script drops and re-creates the test databases. Without the
hold, that run destroys a recovery that is still in progress. With **Hold the 02:00
refresh** ticked, 321Backup writes the flag file (one line: the reason and
`[since <UTC time>Z]`) before it restores anything. The flag stays until someone
clicks **Release hold**, which you can do from the dashboard or the Restore page.

**Where it goes.** Put it **before the line that logs `=== refresh start`**, and
before the script makes the night folder or drops anything. If the script sets a
`trap` before that line, put the snippet after the `trap` too. A held night then
leaves nothing behind: no folder and no `=== refresh start` in the log.

Do not put it after the start line: a held run would then log `=== refresh start`
with no `=== refresh done`, and 321Backup would show that night as *running* and
then *failed*. The script logs one line, for example
`2026-09-30 02:00:01 === refresh HELD by 321Backup (recovery restore of 2026-09-28 (job 41) [since 2026-09-29T14:03:11Z]) — skipping`,
and exits 0, so cron does not report a failure.

**How 321Backup behaves:**
* A held night has no `=== refresh start` (the check runs before that line), so it
  has no folder and no log status.
  The night does not show up in 321Backup, and nothing is copied for it.
* While the hold is set, the dashboard and `GET /api/hold` show it (`on`, `reason`,
  `since`). The weekly verify restore in `VERIFY_MODE=replace` is skipped, so it
  cannot overwrite the recovery either. Side-by-side verify still runs.
* `hold_status().script_patched` is true only when the script contains the flag
  path. If it is false, 321Backup logs a warning on every held restore saying that
  the 02:00 refresh **will still run**.
* If you change `HOLD_FLAG_PATH` in Settings, change the path in this snippet to
  match.

**Without this patch:** the hold checkbox only writes a file that nothing reads.
The next 02:00 run replaces the test databases. A *suffix* restore
(`<db>_rYYYYMMDD`) survives, because the script only drops the original names. A
*replace* restore does not survive.

---

## 2. Checksums: put it after the dump loop

Put this after the `for ... pg_dump ... done` loop that writes `<db>.dump`, once
`globals.sql` is also written, and before the `=== refresh done` log line:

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

Optional dry check of the hold (it runs only the check, not a real refresh):

```bash
sudo install -d -o backup321 /var/lib/321backup
echo "manual test [since $(date -u +%FT%TZ)]" | sudo -u backup321 tee /var/lib/321backup/hold-refresh
sudo /usr/local/bin/refresh-test-db.sh; tail -1 /var/log/pg-refresh.log   # expect "=== refresh HELD ..."
sudo rm /var/lib/321backup/hold-refresh
```

Only run that last block when the hold check really comes before anything the
script does (before `=== refresh start`). Otherwise the script really does refresh.

Once the script is patched, the Restore page stops showing the "script not patched"
warning.

## Summary

| Addition | Without it |
|---|---|
| Hold flag check | "Hold the 02:00 refresh" has no effect. A *replace* recovery is overwritten at 02:00. |
| `SHA256SUMS` | 321Backup computes the sums itself when it first sees a night, so the chain starts there instead of at `pg_dump`. Restores from unchecked headset nights are not verified. |
