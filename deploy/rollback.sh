#!/bin/sh
# Move the app (portal-api + portal-ui, released together) to another released
# version, older or newer, taking care of the database schema.
#
#   ./rollback.sh v1.0.6 --dry-run    show what would happen, change nothing
#   ./rollback.sh v1.0.6              do it
#   ./rollback.sh latest              back to following new releases
#
# Why the schema matters: on every update the migrate container runs
# "alembic upgrade head" and the api only starts once it succeeds. An older
# image does not know newer migrations, so its upgrade fails and the api stays
# down. Going back past a migration therefore needs a downgrade first, run
# with the image that is running now (it knows both versions). A downgrade
# drops the newer columns/tables and their data: a backup is taken before it.
set -eu
cd "$(dirname "$0")"

TARGET=${1:?usage: $0 <version, e.g. v1.0.6, or latest> [--dry-run]}
DRY=${2:-}
COMPOSE="docker compose -f docker-compose.prod.yml"
REGISTRY=$(sed -n 's/^REGISTRY=//p' .env)
REGISTRY=${REGISTRY:-ghcr.io/thien100504}
API_IMAGE="$REGISTRY/tm-portal-api:$TARGET"
CURRENT_TAG=$(sed -n 's/^TAG=//p' .env)

say() { echo "$(date -Is) $*"; }

say "pulling $TARGET"
docker pull -q "$API_IMAGE" > /dev/null
docker pull -q "$REGISTRY/tm-portal-ui:$TARGET" > /dev/null

# Migration revisions: the target version's head, and where the database is now
target_head=$(docker run --rm --entrypoint alembic "$API_IMAGE" heads | awk 'NR==1 {print $1}')
db_rev=$($COMPOSE exec -T postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select version_num from alembic_version"' < /dev/null)

# Does the target version know the database's revision? Then it is the same or
# newer, and its own migrate step upgrades as usual. Otherwise it is older.
if docker run --rm --entrypoint alembic "$API_IMAGE" history | grep -q "$db_rev"; then
  need_downgrade=no
else
  need_downgrade=yes
fi

say "app tag: ${CURRENT_TAG:-latest} -> $TARGET"
say "database revision: $db_rev; $TARGET expects: $target_head; downgrade needed: $need_downgrade"
if [ "$DRY" = "--dry-run" ]; then
  say "dry run: nothing changed"
  exit 0
fi

if [ "$need_downgrade" = yes ]; then
  ./backup.sh pre-rollback
  say "downgrading the database to $target_head with the running image"
  $COMPOSE run --rm --no-deps migrate alembic downgrade "$target_head" < /dev/null
fi

# update.sh (and its cron) keep this version until TAG goes back to latest
sed -i "s/^TAG=.*/TAG=$TARGET/" .env
grep -q '^TAG=' .env || echo "TAG=$TARGET" >> .env
say "starting $TARGET"
./update.sh
# WEB_PORT may be "8080" or "127.0.0.1:8080"
port=$(sed -n 's/^WEB_PORT=//p' .env)
port=${port##*:}
# The api needs a few seconds after "Started"; 401 = up (asks for a login)
for _ in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:${port:-8080}/api/v1/projects" || true)
  [ "$code" = 401 ] && break
  sleep 2
done
say "api answering: HTTP $code; version: $(curl -fsS "http://localhost:${port:-8080}/api/v1/version" 2>/dev/null || echo 'n/a (no /version before v1.0.6)')"
