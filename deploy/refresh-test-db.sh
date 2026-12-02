#!/bin/bash
# refresh-test-db.sh
# Nightly on headset: pull a logical dump of every production database from the
# Patroni cluster VIP, restore it into the local cluster, keep 12 days of dumps.
#
# Runs as the local postgres user. Remote password comes from ~postgres/.pgpass:
#   10.201.2.150:5432:*:dbadmin:<password>
#
# Order matters: every dump is taken and verified BEFORE any local database is
# dropped, so a failed pull leaves yesterday's test copy intact.
#
# 321Backup additions (see ~/321Backup/docs/SCRIPT_PATCH.md):
#   * SHA256SUMS: checksums of every file in the night folder, written right after
#     the dumps, so every later copy (SSD, scrub, restore) is checked against them.
#   * Hold flag: while 321Backup has a recovery in progress, tonight's dumps are still
#     taken and pruning still runs, but the test databases are NOT dropped/restored.

set -euo pipefail
cd /

VIP=10.201.2.150
SRC_PORT=5432
SRC_USER=dbadmin
LOCAL_PORT=5432
BACKUP_ROOT=/home/pgbackups
KEEP_DAYS=12
JOBS=2                          # parallel restore workers; headset has 4 GB RAM, keep this small
HOLD=/var/lib/321backup/hold-refresh   # must match HOLD_FLAG_PATH in 321Backup's .env

TODAY=$(date +%F)
DIR="$BACKUP_ROOT/$TODAY"
SYSLOG_HOST=10.201.2.102
SYSLOG_PORT=514
log() {
  echo "$(date '+%F %T') $*"
  logger -t pg-refresh -p local0.info -n "$SYSLOG_HOST" -P "$SYSLOG_PORT" -d -- "$*" 2>/dev/null || true
}
trap 'log "ERROR: refresh aborted with exit $? at line $LINENO"' ERR

mkdir -p "$DIR"
# A re-run on the same day rewrites the dumps: drop the old checksums first, so a run
# that fails part-way leaves a folder with no sums (321Backup treats it as invalid and
# does not copy it) rather than old sums next to half-written dumps.
rm -f -- "$DIR/SHA256SUMS" "$DIR/SHA256SUMS.tmp"
log "=== refresh start -> $DIR"

# 1. Which databases exist on production right now (new ones are picked up automatically)
mapfile -t DBS < <(psql -h "$VIP" -p "$SRC_PORT" -U "$SRC_USER" -d postgres -Atc \
  "SELECT datname FROM pg_database
   WHERE datallowconn AND datname NOT IN ('postgres','template0','template1')
   ORDER BY 1")
[ "${#DBS[@]}" -gt 0 ] || { log "ERROR: no databases listed on $VIP, aborting"; exit 1; }
log "databases: ${DBS[*]}"

# 2. Dump roles and each database
pg_dumpall -h "$VIP" -p "$SRC_PORT" -U "$SRC_USER" --globals-only > "$DIR/globals.sql"
for db in "${DBS[@]}"; do
  log "dumping $db"
  pg_dump -h "$VIP" -p "$SRC_PORT" -U "$SRC_USER" -Fc -f "$DIR/$db.dump" "$db"
  pg_restore -l "$DIR/$db.dump" > /dev/null          # archive must be readable or we stop here
done

# 2b. 321Backup: checksums of every file in the night folder. This must be the LAST
#     thing written into $DIR: 321Backup requires SHA256SUMS to list exactly the
#     regular files in the folder. Written to .tmp and renamed, so a crash never
#     leaves a half-written SHA256SUMS.
(
  cd "$DIR" || exit 1
  files=()
  for f in *; do
    [[ -f "$f" && ! -L "$f" && "$f" != SHA256SUMS* ]] && files+=("$f")
  done
  sha256sum -- "${files[@]}" > SHA256SUMS.tmp && mv SHA256SUMS.tmp SHA256SUMS
)
log "dumps complete, $(du -sh "$DIR" | cut -f1) on disk, SHA256SUMS written"

# 3. Restore locally, unless 321Backup holds the refresh (a recovery is in progress in
#    the test cluster). A symbolic link at the flag path also counts as held, but is
#    never read through.
if [ -e "$HOLD" ] || [ -L "$HOLD" ]; then
  reason=""
  if [ -f "$HOLD" ] && [ ! -L "$HOLD" ]; then
    reason=$(head -c 200 -- "$HOLD" | tr -cd '[:print:]')
  fi
  log "321Backup HOLD (${reason:-no reason given}): dumps written, test databases NOT refreshed"
else
  # Roles first (CREATE ROLE for ones that already exist errors harmlessly),
  # then drop and recreate each database from its dump, owner and encoding included.
  psql -p "$LOCAL_PORT" -d postgres -q -f "$DIR/globals.sql" 2>&1 | grep -v 'already exists' || true
  for db in "${DBS[@]}"; do
    log "restoring $db"
    psql -p "$LOCAL_PORT" -d postgres -qc "DROP DATABASE IF EXISTS \"$db\" WITH (FORCE);"
    if ! pg_restore -p "$LOCAL_PORT" -d postgres --create -j "$JOBS" "$DIR/$db.dump"; then
      log "WARNING: pg_restore reported errors for $db (see above); database is present but check it"
    fi
  done
fi

# 4. Prune dump directories older than KEEP_DAYS (runs during a hold too; copies on the
#    321Backup SSDs are pruned separately by 321Backup)
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +"$KEEP_DAYS" -print -exec rm -rf {} + \
  | sed 's/^/pruned /' || true

log "=== refresh done"
