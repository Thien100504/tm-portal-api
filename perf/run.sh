#!/bin/sh
# Load test of the current release (API 1.0.34 with two worker processes) on the production VM, against an isolated copy of the
# stack: compose project "perf", its own volumes and databases, web only on
# 127.0.0.1:8098. Same scenario as the 1.0.17 / 1.0.18 runs (stepped.js: 25, 50
# and 100 users, 2 minutes each, 60 accounts, 6 projects x 40 tasks), API with
# one Uvicorn process like production. Removes the copy (and its volumes) at the
# end. Prints no secret values.

cd "$(dirname "$0")"
# the deploy files of this repository, next to the script (the VM copy has only this folder)
[ -f docker-compose.prod.yml ] || cp ../deploy/docker-compose.prod.yml .
[ -f init-db.sql ] || cp ../deploy/init-db.sql .
r() { python3 -c "import secrets;print(secrets.token_urlsafe($1))"; }
[ -f .env ] || cat > .env <<ENV
TAG=latest
NOTIFY_TAG=latest
WEB_BIND=127.0.0.1
WEB_PORT=8098
POSTGRES_PASSWORD=$(r 18)
RABBITMQ_PASSWORD=$(r 18)
SECRET_KEY=$(r 48)
INTERNAL_API_TOKEN=$(r 32)
ADMIN_EMAIL=admin@example.com
ADMIN_PASSWORD=Perf$(r 9)A1
PUBLIC_APP_URL=http://localhost:8098
ENV
chmod 600 .env
C="docker compose -p perf -f docker-compose.prod.yml"
$C config -q || { echo "compose config failed"; exit 1; }
echo "start $(date +%T), load before: $(cut -d' ' -f1-3 /proc/loadavg)"
$C down -v --remove-orphans >/dev/null 2>&1 || true
$C pull -q
$C up -d >/dev/null 2>&1; sleep 30; $C up -d >/dev/null 2>&1
n=0; until curl -s -m 3 127.0.0.1:8098/api/v1/version | grep -q version; do n=$((n+1)); [ $n -gt 60 ] && { echo "API did not start"; $C ps; exit 1; }; sleep 3; done
echo "up: api $(curl -s 127.0.0.1:8098/api/v1/version) | $(docker exec perf-api-1 sh -c 'cat /proc/1/cmdline | tr "\000" " "')"
docker inspect -f '{{.Config.Image}}' perf-api-1 perf-notify-1 perf-web-1
echo "uvicorn worker processes in api: $(docker top perf-api-1 -o pid,args | grep -c spawn_main)"
JS=$(curl -s 127.0.0.1:8098/ | grep -o 'assets/index-[^"]*\.js' | head -1)
echo "web: $(curl -s 127.0.0.1:8098/$JS | grep -o '"v1\.0\.[0-9]*"' | head -1)"
O=results/${RUN:-vm-v1034-w2}; rm -rf $O; mkdir -p $O; chmod 777 $O  # k6 in its container is not root
( while [ ! -f "$O/done" ]; do docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' | grep -E '^perf-' | sed "s/^/$(date +%s),/" >> "$O/stats.csv"; sleep 5; done ) &
SP=$!
date +%s > $O/start
docker run --rm --network perf_default -e USERS=60 -v "$PWD:/scripts:ro" -v "$PWD/$O:/out" grafana/k6:0.57.0 run --quiet /scripts/stepped.js > $O/k6.log 2>&1 || true
date +%s > $O/end
touch $O/done; wait $SP 2>/dev/null || true
$C logs --no-color api 2>&1 | grep -ciE "error|QueuePool" > $O/api_error_lines.txt || true
$C down -v --remove-orphans >/dev/null 2>&1
ls -la $O
echo "ALL DONE $(date +%T)"
