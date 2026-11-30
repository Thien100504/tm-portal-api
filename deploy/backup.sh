#!/bin/sh
# Back up the TaskManager database with pg_dump (custom format: compressed,
# restored with ./restore.sh).
#
#   ./backup.sh                 nightly (cron): keeps 7 daily dumps, and every
#                               Sunday's dump is also kept as one of 4 weekly ones
#   ./backup.sh pre-update      run by update.sh before new images migrate the database
#   ./backup.sh pre-rollback    run by rollback.sh before a migration downgrade
#
# Each run dumps portal-api's database (taskmanager-<time>.dump) and, once it
# exists, worker.notify's own one (taskmanager_notify-<time>.dump, name from
# NOTIFY_POSTGRES_DB in .env).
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
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
NOTIFY_DB=$(sed -n 's/^NOTIFY_POSTGRES_DB=//p' .env 2>/dev/null | tail -n 1)
NOTIFY_DB=${NOTIFY_DB:-taskmanager_notify}

# dump <database> <file>: inside the postgres container, to a temporary name
# first so a failed dump never looks like a good one
# (stdin from /dev/null: exec would otherwise read whatever calls this script)
dump() {
  $COMPOSE exec -T -e DB="$1" postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$DB" -Fc' < /dev/null > "$2.part"
  # A dump the server cannot list is not a backup
  $COMPOSE exec -T postgres pg_restore --list < "$2.part" > /dev/null
  mv "$2.part" "$2"
  chmod 600 "$2"
  echo "$(date -Is) backup $KIND: $2 ($(du -h "$2" | cut -f1))"
}

FILE="$DIR/$KIND/taskmanager-$STAMP.dump"
dump "$($COMPOSE exec -T postgres sh -c 'echo "$POSTGRES_DB"' < /dev/null)" "$FILE"
FILES=$FILE
if $COMPOSE exec -T -e DB="$NOTIFY_DB" postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -lqtA | cut -d"|" -f1 | grep -qx "$DB"' < /dev/null; then
  NFILE="$DIR/$KIND/taskmanager_notify-$STAMP.dump"
  dump "$NOTIFY_DB" "$NFILE"
  FILES="$FILES $NFILE"
fi

# Keep only the newest $2 dumps of each database in $1
prune() {
  for db in taskmanager taskmanager_notify; do
    ls -1t "$DIR/$1/$db"-*.dump 2>/dev/null | tail -n +"$(($2 + 1))" | xargs -r rm -f
  done
}

case $KIND in
  daily)
    if [ "$(date -u +%u)" = 7 ]; then
      mkdir -p "$DIR/weekly"
      # shellcheck disable=SC2086
      cp -p $FILES "$DIR/weekly/"
    fi
    prune daily 7
    prune weekly 4
    ;;
  pre-update | pre-rollback) prune "$KIND" 5 ;;
esac
