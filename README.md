# 🚀 Portal API - Task Manager Backend

This repository contains the full Backend, DB and Message Broker source code for the Task Manager AI system.

## 🛠️ Tech Stack
- **Backend:** Python 3.11, FastAPI, SQLAlchemy 2.0, Alembic
- **Database:** PostgreSQL 15
- **Cache / PubSub:** Redis 7
- **Message broker:** RabbitMQ (events to worker.notify and ai-worker; written to a transactional outbox table with the change, published with publisher confirms after the commit)
- **Reverse Proxy:** Nginx

## ⚡ Quick Start (Local Development)

### 1. Configure the environment
```bash
cp .env.example .env
# Edit .env if needed
```

### 2. Start the supporting services (DB, Redis, MQ)
```bash
make up
```

### 3. Run Database Migrations
```bash
make migrate
```

### 4. Create the default Admin account
```bash
make create-admin
```

### 5. Run the Backend (Live Reload)
```bash
make dev-backend
```

Once running, the API docs are served at `http://localhost:8000/docs`.

## 🚀 CI/CD
GitHub Actions (`.github/workflows/ci.yml`, details in `docs/ci.md`): Lint, Format, Tests (coverage gate 80%), Migrations, the UI contract and Security (TruffleHog, CodeQL, OSV-Scanner, zizmor). Images for amd64 and arm64 are built on native runners once they pass and published to GHCR on `main` and version tags; the server pulls them itself (`deploy/update.sh`).

In production (`ENVIRONMENT=production`) the API refuses to start with the example `SECRET_KEY` or one shorter than 32 characters, or without `INTERNAL_API_TOKEN`; and when Redis is down, sign-in and token refresh answer 503 instead of skipping the lockout and single-use refresh tokens (`AUTH_REDIS_FAIL_CLOSED`).

## License

[MIT](LICENSE) © 2026 Võ Minh Thiện
