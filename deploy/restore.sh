#!/bin/sh
# Restore the TaskManager database from a dump made by backup.sh.
#
#   ./restore.sh backups/daily/taskmanager-20261129T020000Z.dump
#   ./restore.sh backups/daily/taskmanager_notify-20261129T020000Z.dump
#
# The file name says which database it goes into: taskmanager_notify-* into
# worker.notify's own one (NOTIFY_POSTGRES_DB), anything else into portal-api's.
# Replaces everything in the database with the dump. The app is stopped while
# it runs, and a pre-rollback dump of the current data is taken first, so the
# restore itself can be undone.
set -eu
cd "$(dirname "$0")"

DUMP=${1:?usage: $0 <dump file>}
[ -s "$DUMP" ] || { echo "no such dump: $DUMP" >&2; exit 2; }

COMPOSE="docker compose -f docker-compose.prod.yml"
case $(basename "$DUMP") in
  taskmanager_notify-*)
    DB=$(sed -n 's/^NOTIFY_POSTGRES_DB=//p' .env 2>/dev/null | tail -n 1)
    DB=${DB:-taskmanager_notify}
    ;;
  *) DB=$($COMPOSE exec -T postgres sh -c 'echo "$POSTGRES_DB"' < /dev/null) ;;
esac
APP="api automation-worker scheduler ai-worker notify web"

# The dump must be readable before anything is touched
$COMPOSE exec -T postgres pg_restore --list < "$DUMP" > /dev/null

./backup.sh pre-rollback

echo "$(date -Is) stopping the app"
# shellcheck disable=SC2086
$COMPOSE --profile ai stop $APP

echo "$(date -Is) restoring $DUMP into $DB"
# --clean --if-exists drops what the dump recreates; one transaction, so a
# failed restore leaves the database as it was
$COMPOSE exec -T -e DB="$DB" postgres sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$DB" --clean --if-exists --no-owner --single-transaction' \
  < "$DUMP"

echo "$(date -Is) starting the app"
./update.sh
echo "$(date -Is) restore done"
