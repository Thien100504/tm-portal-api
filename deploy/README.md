# Server operations

Files in this folder live in `/opt/taskmanager` on the server, next to its `.env` (copy of `.env.example`).
`update.sh` keeps them in step with the release: they ship inside the API image, and a
changed file replaces the server's copy (the old one is kept as `<file>.before-<time>`).
`.env` is never touched: a new variable the compose file needs still goes there by hand.

| Script | What it does |
|---|---|
| `update.sh` | Pulls the images for `TAG` / `NOTIFY_TAG`, takes the deploy files (compose file, these scripts) from the new API image, backs up the database when an image changed (new images migrate it on start), then starts them |
| `backup.sh` | `pg_dump` of portal-api's database and worker.notify's own one into `backups/` (7 daily, 4 weekly, 5 before each update / rollback, per database) |
| `restore.sh <dump>` | Replaces a database with a dump: `taskmanager_notify-*` files go into worker.notify's, the others into portal-api's (backs up the current data first) |
| `rollback.sh <vX.Y.Z\|latest> [--dry-run]` | Moves portal-api + portal-ui to another release, downgrading the database first when that release is older |

## Upgrading to the release with WEB_BIND (fix/review-high)

The web container now publishes `WEB_PORT` on **127.0.0.1 only** (`WEB_BIND`,
default `127.0.0.1`), so only a reverse proxy running on this host reaches it.
Before `update.sh`, check `deploy/.env`:

- the proxy (Caddy) runs on the host, e.g. `systemctl status caddy`: nothing to do;
- it runs in a container or on another machine: add `WEB_BIND=0.0.0.0`, or the
  site stops answering. With `0.0.0.0` the port must stay closed to the
  internet (firewall), or a forged `X-Forwarded-For` gets past the sign-in rate
  limit again;
- set `PUBLIC_APP_URL` (e.g. `https://tm.example.com`): worker.notify builds
  the "View details" links of emails and Telegram messages from it.

## Cron (root)

```
*/5 * * * * root /opt/taskmanager/update.sh >> /var/log/taskmanager-update.log 2>&1
15 2 * * * root /opt/taskmanager/backup.sh >> /var/log/taskmanager-backup.log 2>&1
```

Copy dumps off the server too (another machine or object storage): a dump on the same disk does not survive losing the server.

## worker.notify's own database

Notifications live in worker.notify's own database (`NOTIFY_POSTGRES_DB`, default
`taskmanager_notify`), which it creates and migrates when it starts. Moving an
existing server (once, after pulling a worker.notify that has its own database):

```bash
sudo ./backup.sh pre-update                # a dump of taskmanager first
sudo docker compose -f docker-compose.prod.yml up -d notify   # creates + migrates taskmanager_notify
# source = the same server and credentials, portal-api's database (POSTGRES_DB)
sudo docker compose -f docker-compose.prod.yml exec -T notify sh -c \
  'python -m scripts.copy_legacy_notifications "${DATABASE_URL%/*}/taskmanager"'
```

The copy can run again safely (rows already there are skipped). portal-api's old
`notifications` table stays until a later release drops it.

## Going back to an earlier release

```
./rollback.sh v1.0.6 --dry-run   # shows the database revisions and whether a downgrade is needed
./rollback.sh v1.0.6
./rollback.sh latest             # follow new releases again
```

Why not only change `TAG`: on start the `migrate` container runs `alembic upgrade head`, and the api waits for it. An older image does not know newer migrations, so it fails and the api stays down. `rollback.sh` downgrades the database with the image that is running now (it knows both versions), after a backup: a downgrade drops the newer columns and tables with their data. To get that data back after moving forward again, restore the `pre-rollback` dump.

Prefer releasing a fix over rolling back for small problems.
