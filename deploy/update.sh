#!/bin/sh
# Pull-based deploy: the VM checks the registry itself, so GitHub needs no SSH
# access to the server. Run it from cron, for example every 5 minutes:
#   */5 * * * * /opt/taskmanager/update.sh >> /opt/taskmanager/update.log 2>&1
# Only containers whose image changed are recreated; the rest keep running.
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

before=$($COMPOSE $PROFILES images -q 2>/dev/null | sort | tr '\n' ' ')
$COMPOSE $PROFILES pull -q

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
    for repo in tm-portal-api tm-portal-ui tm-worker.notify; do
        docker image prune -f --filter "label=org.opencontainers.image.title=$repo" >/dev/null
    done
fi
