#!/bin/sh
# Pull-based deploy: the VM checks the registry itself, so GitHub needs no SSH
# access to the server. Run it from cron, for example every 5 minutes:
#   */5 * * * * /opt/taskmanager/update.sh >> /opt/taskmanager/update.log 2>&1
# Only containers whose image changed are recreated; the rest keep running.
# The deploy files (this script, the compose file, backup/restore/rollback)
# come from the API image just pulled, so a release that adds a service or a
# variable needs no manual copy: see sync_deploy_files.
# New images run the database migrations on start, so the database is backed
# up (./backup.sh pre-update) before they start.
set -eu
cd "$(dirname "$0")"

# One run at a time: a slow pull (or backup) can outlast the 5-minute cron
# interval, and two runs would back up and recreate containers together.
exec 9>.update.lock
if ! flock -n 9; then
    echo "$(date -Is) another update is still running, skipped"
    exit 0
fi
COMPOSE="docker compose -f docker-compose.prod.yml"
PROFILES=""
# start the AI worker as well once an AI key is configured
if grep -qE '^(NVIDIA|OPENAI)_API_KEY=..*' .env; then PROFILES="--profile ai"; fi

# Image IDs the running containers use, and the ones the config now points to
running_images() {
    $COMPOSE $PROFILES ps -q 2>/dev/null | xargs -r docker inspect -f '{{.Image}}' | sort -u
}
wanted_images() {
    $COMPOSE $PROFILES config --images | sort -u | xargs -r docker image inspect -f '{{.Id}}' 2>/dev/null | sort -u
}

# deploy/ is copied into the API image with the app. Take the files from the
# image just pulled; a changed one replaces the local copy (kept as
# <file>.before-<time>), after the new compose file is checked against .env.
DEPLOY_FILES="docker-compose.prod.yml update.sh backup.sh restore.sh rollback.sh init-db.sql"
sync_deploy_files() {
    image=$($COMPOSE config --images | grep '/tm-portal-api:' | head -n 1)
    [ -n "$image" ] || return 0
    tmp=$(mktemp -d)
    cid=$(docker create "$image") || { rm -rf "$tmp"; return 0; }
    docker cp -q "$cid:/app/deploy/." "$tmp" >/dev/null 2>&1 || true
    docker rm "$cid" >/dev/null
    if [ -f "$tmp/docker-compose.prod.yml" ] \
        && ! docker compose --project-directory . -f "$tmp/docker-compose.prod.yml" config -q; then
        echo "$(date -Is) the image's docker-compose.prod.yml does not fit this .env, deploy files kept"
        rm -rf "$tmp"
        return 0
    fi
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    changed=""
    for f in $DEPLOY_FILES; do
        [ -s "$tmp/$f" ] || continue
        cmp -s "$tmp/$f" "$f" && continue
        [ -f "$f" ] && cp -p "$f" "$f.before-$stamp"
        cp "$tmp/$f" "$f.new"
        case "$f" in *.sh) chmod 755 "$f.new" ;; esac
        mv "$f.new" "$f"
        changed="$changed $f"
    done
    rm -rf "$tmp"
    [ -z "$changed" ] && return 0
    echo "$(date -Is) deploy files updated from $image:$changed"
    case "$changed" in
        # run again with the new files: the new compose file may name new
        # images to pull; once only, so a bad image cannot loop
        *docker-compose.prod.yml*|*update.sh*)
            if [ -z "${TM_DEPLOY_SYNCED:-}" ]; then
                TM_DEPLOY_SYNCED=1 exec ./update.sh
            fi
            ;;
    esac
    return 0
}

before=$($COMPOSE $PROFILES images -q 2>/dev/null | sort | tr '\n' ' ')
$COMPOSE $PROFILES pull -q
sync_deploy_files

# Something is about to change and the database is up: back it up first
running=$(mktemp)
running_images > "$running"
new=$(wanted_images | grep -vxF -f "$running" || true)
rm -f "$running"
if [ -n "$new" ] && [ -n "$($COMPOSE ps -q --status running postgres 2>/dev/null)" ]; then
    ./backup.sh pre-update
fi

$COMPOSE $PROFILES up -d --remove-orphans
after=$($COMPOSE $PROFILES images -q 2>/dev/null | sort | tr '\n' ' ')

if [ "$before" != "$after" ]; then
    echo "$(date -Is) updated to new images"
    # remove only this project's old images, never other images on the server
    for repo in tm-portal-api tm-portal-ui tm-worker.notify tm-docs; do
        docker image prune -f --filter "label=org.opencontainers.image.title=$repo" >/dev/null
    done
fi
