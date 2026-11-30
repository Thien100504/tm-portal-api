# Server operations

Files in this folder live in `/opt/taskmanager` on the server, next to its `.env` (copy of `.env.example`).

| Script | What it does |
|---|---|
| `update.sh` | Pulls the images for `TAG` / `NOTIFY_TAG`, backs up the database when an image changed (new images migrate it on start), then starts them |
| `backup.sh` | `pg_dump` of the database into `backups/` (7 daily, 4 weekly, 5 before each update / rollback) |
| `restore.sh <dump>` | Replaces the database with a dump (backs up the current data first) |
| `rollback.sh <vX.Y.Z\|latest> [--dry-run]` | Moves portal-api + portal-ui to another release, downgrading the database first when that release is older |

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
./backup.sh pre-split                      # a dump of taskmanager first
docker compose -f docker-compose.prod.yml up -d notify   # creates + migrates taskmanager_notify
docker compose -f docker-compose.prod.yml exec notify \
  python -m scripts.copy_legacy_notifications \
  "postgresql+asyncpg://$POSTGRES_USER:$POSTGRES_PASSWORD@postgres:5432/taskmanager"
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
