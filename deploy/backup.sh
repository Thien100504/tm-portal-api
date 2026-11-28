#!/bin/sh
# Back up the TaskManager database with pg_dump (custom format: compressed,
# restored with ./restore.sh).
#
#   ./backup.sh                 nightly (cron): keeps 7 daily dumps, and every
#                               Sunday's dump is also kept as one of 4 weekly ones
#   ./backup.sh pre-update      run by update.sh before new images migrate the database
#   ./backup.sh pre-rollback    run by rollback.sh before a migration downgrade
#
# Dumps go to $BACKUP_DIR (default ./backups). Copy them off this server as well:
# a dump on the same disk does not survive losing the server.
set -eu
cd "$(dirname "$0")"

KIND=${1:-daily}
DIR=${BACKUP_DIR:-./backups}
COMPOSE="docker compose -f docker-compose.prod.yml"

case $KIND in
  daily | pre-update | pre-rollback) ;;
  *) echo "usage: $0 [daily|pre-update|pre-rollback]" >&2; exit 2 ;;
esac

mkdir -p "$DIR/$KIND"
chmod 700 "$DIR"
FILE="$DIR/$KIND/taskmanager-$(date -u +%Y%m%dT%H%M%SZ).dump"

# Dump inside the postgres container, write to a temporary name first so a
# failed dump never looks like a good one
# (stdin from /dev/null: exec would otherwise read whatever calls this script)
$COMPOSE exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' < /dev/null > "$FILE.part"
# A dump the server cannot list is not a backup
$COMPOSE exec -T postgres pg_restore --list < "$FILE.part" > /dev/null
mv "$FILE.part" "$FILE"
chmod 600 "$FILE"

# Keep only the newest $2 dumps in $1
prune() {
  ls -1t "$DIR/$1"/*.dump 2>/dev/null | tail -n +"$(($2 + 1))" | xargs -r rm -f
}

case $KIND in
  daily)
    if [ "$(date -u +%u)" = 7 ]; then
      mkdir -p "$DIR/weekly"
      cp -p "$FILE" "$DIR/weekly/"
    fi
    prune daily 7
    prune weekly 4
    ;;
  pre-update | pre-rollback) prune "$KIND" 5 ;;
esac

echo "$(date -Is) backup $KIND: $FILE ($(du -h "$FILE" | cut -f1))"
