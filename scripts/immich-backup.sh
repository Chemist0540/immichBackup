#!/bin/bash
set -uo pipefail

SOURCE=/opt/immich/library
COMPOSE_DIR=/opt/immich
LOG=/var/log/immich-backup.log
REMOTE=SolusBackupCrypt:
DB_BACKUP_DIR=/opt/immich/library/db-backup
DB_KEEP_DAYS=7
DUMP="$DB_BACKUP_DIR/immich-db-$(date +%Y-%m-%d).sql.gz"
TMP="$DUMP.partial"

log() { echo "=== $(date) $* ===" >> "$LOG"; }

# Only one backup at a time
exec 9>/var/lock/immich-backup.lock
flock -n 9 || { log "Another backup is already running, exiting"; exit 1; }

# Always restart Immich, even if the script fails or is interrupted
cleanup() {
  rm -f "$TMP"
  cd "$COMPOSE_DIR" && docker compose up -d >> "$LOG" 2>&1
}
trap cleanup EXIT
trap 'log "Interrupted"; exit 1' INT TERM HUP

log "Starting backup"

# 1. Stop the Immich server (postgres stays up for the dump)
cd "$COMPOSE_DIR" && docker compose stop immich-server >> "$LOG" 2>&1 || true

# 2. Dump to a temp file, then verify it before keeping it
log "Dumping database"
dump_ok=0
if docker exec immich_postgres pg_dumpall --clean --if-exists --username=postgres 2>>"$LOG" \
     | gzip > "$TMP" \
   && gzip -t "$TMP" \
   && zcat "$TMP" | tail -n 5 | grep "PostgreSQL database cluster dump complete" > /dev/null; then
  dump_ok=1
fi
if [ "$dump_ok" -ne 1 ]; then
  log "FAILED: database dump invalid, previous backups left untouched"
  exit 1
fi
mv -f "$TMP" "$DUMP"

# 3. Prune old dumps (only after a verified new one exists)
find "$DB_BACKUP_DIR" -name 'immich-db-2*.sql.gz' -mtime +"$DB_KEEP_DAYS" -delete

# 4. Sync to TrueNAS (encrypted)
log "Starting rclone sync"
rclone sync --fast-list --transfers 16 --checkers 8 --retries 3 \
  --log-file "$LOG" --log-level INFO "$SOURCE" "$REMOTE"
rc=$?
if [ "$rc" -ne 0 ]; then
  log "FAILED: rclone exited with $rc"
  exit "$rc"
fi

log "Backup complete"
