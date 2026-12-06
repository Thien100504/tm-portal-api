# Load and functional tests (thesis report, sections 4.4 and 4.5)

Scripts behind the numbers in the report, kept here so they can be run again.

| File | What it does |
|---|---|
| `stepped.js` | k6: 25, 50 and 100 virtual users, 2 minutes each (report tables 4.12 and 4.13) |
| `load.js` | k6: ramp 0 → 50 → 100 → 200 users on a development machine (tables 4.11 and 4.14) |
| `run.sh` | on the server: starts an isolated copy of the stack (compose project `perf`, its own volumes and databases, web only on `127.0.0.1:8098`), runs `stepped.js` with `docker stats` every 5 s, then removes the copy |
| `ft.py` | the functional test cases of section 4.4, run against such a copy |

Each virtual user repeats a real session: dashboard and unread count, project list and board,
about one visit in four creates a task and changes its status, then the notification list, with
1–3 s pauses. Setup creates 60 accounts, one team workspace and 6 projects of 40 tasks; it talks to
the API directly (`http://api:8000`) so the sign-in rate limit of nginx does not block it, while the
measured traffic goes through nginx (`http://web`) like a browser. Threshold: errors < 1 % and
p95 < 1 s.

## Run

On the server (Docker, compose v2, python3), from a copy of this folder:

```sh
sudo sh run.sh                     # images: TAG / NOTIFY_TAG in .env (latest by default)
RUN=my-run sudo -E sh run.sh       # results/my-run/{summary.json,stats.csv,k6.log}
```

`run.sh` writes a `.env` with random secrets on its first run (kept, mode 600) and copies
`../deploy/docker-compose.prod.yml` and `../deploy/init-db.sql` next to itself when they are
missing. The worker count follows the image (`WEB_CONCURRENCY`, 2 since 1.0.34).

Functional tests, while a copy is up (before `run.sh` removes it, or with your own copy):

```sh
docker run --rm --network perf_default -v "$PWD:/w" -v "$PWD/results:/out" python:3.11-slim   sh -c "pip install -q httpx websockets && python /w/ft.py"
```

`ft.py` was written for the 1.0.17 – 1.0.18 runs; some list responses are paginated since then,
so a few cases may need their parsing updated before they pass on a newer version.

Per load level, from a k6 summary:

```sh
python3 - results/my-run/summary.json <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))["metrics"]
for t in ("vu25", "vu50", "vu100"):
    d = m[f"http_req_duration{{stage:{t}}}"]["values"]
    n = m[f"http_reqs{{stage:{t}}}"]["values"]["count"]
    f = m[f"http_req_failed{{stage:{t}}}"]["values"]["rate"]
    print(t, "req/s", round(n / 120, 1), "fail %", round(f * 100, 2),
          "p50", round(d["med"]), "p95", round(d["p(95)"]), "p99", round(d["p(99)"]))
PY
```
