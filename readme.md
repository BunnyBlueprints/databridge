# DataBridge

Open-source data integration and scheduled batch synchronization engine with encrypted credential storage, schema discovery, field mapping, checkpointed reliability, lease-fenced recovery, and run observability.

> **Authentication & Deployment Security Boundary:** DataBridge implements single-organization, multi-user authentication (Argon2id passwords, HttpOnly server-side sessions in PostgreSQL, double-submit CSRF + trusted Origin checks, and `admin` / `operator` / `viewer` RBAC). No default admin credentials exist—provision the first administrator via `python -m app.cli.users create-admin`. Production deployments (`APP_ENV=production`) must serve over HTTPS with `AUTH_COOKIE_SECURE=true` and explicit `AUTH_TRUSTED_ORIGINS` / `CORS_ALLOWED_ORIGINS`. DataBridge does not implement SaaS multi-tenant workspace isolation.

## Implemented Capabilities

- **Connectors & Safe Testing**
  - **PostgreSQL** (`psycopg` 3 async): connection testing, live catalog schema discovery, full-load and incremental (`timestamp` & `monotonic_id`) extraction and writes (`insert_only`, `upsert` with conflict keys, single-transaction or per-batch commit).
  - **MongoDB** (`pymongo` `AsyncMongoClient`): connection testing (`mongodb://`, `mongodb+srv://`), schema inference, full-load and incremental (`timestamp` & `monotonic_id`) extraction and batched per-batch writes.
  - **MySQL**, **REST API**, **CSV**, and **JSON**: connection testing (including SSRF-pinned transport for REST API) and schema discovery supported; runtime pipeline execution is explicitly gated off (`executionImplemented: false`) in v0.1.0.
- **Encrypted Credential Storage**: AES-256-GCM envelope encryption (`CREDENTIAL_ENCRYPTION_KEYS`, versioned keyring with AAD binding `{connection_id}:{connector_type}:{key_version}`).
- **Schema Mapping & Pipeline Validation**: Direct, constant, trim, lowercase, uppercase, cast transforms with schema drift checks and conflict-key validation.
- **Reliability & Recovery**:
  - Durable batch checkpoints (`sync_checkpoints`) with deterministic idempotency keys (`snapshot_fingerprint` + `source_boundary`).
  - Bounded exponential-backoff retries, cooperative cancellation, ambiguous-write intervention detection, and startup/manual crash recovery.
  - Background execution lease renewal and PostgreSQL lease-expiry fencing (`recovery_claim_id` + `recovery_lease_expires_at >= NOW()`) to prevent split-brain writes from stalled workers.
  - PostgreSQL advisory-locked global execution concurrency admission control across manual runs, scheduled dispatches, and crash recovery.
- **Automated Scheduling & Observability**:
  - Interval and Cron (`croniter`) pipeline schedules with misfire policies (`coalesce`, `skip`), worker instance ownership tracking (`worker_instances`), and atomic `FOR UPDATE SKIP LOCKED` dispatching.
  - Structured execution logs (`sync_execution_logs`) with secret/username redaction, batch metrics, configurable log retention cleanup (with dry-run preview), and real-time Dashboard, Run Monitor, Schedules, and Settings diagnostics UI.

## Repository Layout

```text
databridge/
├── apps/
│   ├── api/                 # FastAPI backend, auth/RBAC, execution engine, scheduler, SQL migrations (0001..0013)
│   ├── web/                 # React 19 + TypeScript + Vite + Tailwind CSS v4 frontend
│   └── worker/              # Reserved workspace placeholder (scheduling & execution run inside apps/api)
├── packages/shared/         # Reserved shared workspace placeholder
├── docs/                    # Architecture specs (Tasks 04-12) and usage documentation
├── scripts/                 # Backup/restore helpers, sync benchmark harness, Playwright E2E scripts
├── docker-compose.yml       # Local-bound Postgres 16 + migrate + API + Nginx Web stack
└── .github/workflows/ci.yml # CI pipeline (Ruff, Pytest + live PG16/Mongo8, ESLint, Vite build, E2E)
```

## Quick Start (Docker Compose)

Docker builds and compose topology are provided for containerized evaluation (`docker` CLI execution was not run in the release environment because Docker is not installed on the build host; verify locally on your Docker Engine).

```bash
cp .env.docker.example .env
# Edit .env and replace POSTGRES_PASSWORD and CREDENTIAL_ENCRYPTION_KEYS with real generated secrets
docker compose up --build -d
```

- Web UI: `http://127.0.0.1:5173` (Nginx serving built static assets and proxying `/api/` & `/health` to `api:8000`)
- Backend API: `http://127.0.0.1:8000`
- PostgreSQL 16 stays isolated on `databridge_internal` (not bound to host ports).

## Local Development Setup

### Prerequisites

- Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)
- Node.js 22+ and `npm`
- PostgreSQL 16 (`psql`, `pg_dump`, `pg_restore` for metadata persistence & backups)
- Optional: MongoDB 8 (`mongod`, `mongosh`) for MongoDB integration testing

### 1. Backend API & Migrations

```bash
cd apps/api
cp .env.example .env
# Generate an encryption key and set DATABASE_URL + CREDENTIAL_ENCRYPTION_KEYS in .env
python3 -c 'import base64, json, os; print(json.dumps({"k1": base64.b64encode(os.urandom(32)).decode()}))'

uv sync --dev
uv run python -m app.db.cli migrate
# Provision initial administrator interactively (hidden getpass prompt, no default credentials)
uv run python -m app.cli.users create-admin
uv run uvicorn app.main:app --app-dir src --host 127.0.0.1 --port 8000 --reload
```

### 2. Frontend Web UI

```bash
npm ci
cd apps/web
npm run dev
```

Visit `http://localhost:5173` (Vite proxies `/api` and `/health` requests when configured or set `VITE_API_BASE_URL=http://127.0.0.1:8000`).

## Operations & Backups

### Metadata Database Backup & Restore

Database backups exclude `CREDENTIAL_ENCRYPTION_KEYS`—back up your JSON keyring independently in your secret manager.

```bash
# Create compressed pg_dump custom archive
DATABASE_URL="$DATABASE_URL" ./scripts/backup_metadata.sh ./backups/databridge_meta.dump

# Stop DataBridge servers first, keep SCHEDULER_ENABLED=false, and restore safely.
# Restored pending/running/retrying/recovering runs are halted as intervention_required until explicitly authorized.
DATABASE_URL="$TARGET_DATABASE_URL" SCHEDULER_ENABLED=false ./scripts/restore_metadata.sh ./backups/databridge_meta.dump --yes-restore

# Verify restored state cleanly with both scheduling and auto-recovery disabled:
SCHEDULER_ENABLED=false EXECUTION_AUTO_RECOVERY_ON_STARTUP=false uv run uvicorn app.main:app --app-dir src --host 127.0.0.1 --port 8000
```

### Verification & Benchmarks

```bash
# Backend lint, offline & live DB tests (set DATABRIDGE_TEST_DATABASE_URL / DATABRIDGE_TEST_MONGO_URI for live DB suites)
cd apps/api && uv run ruff format --check src tests && uv run ruff check src tests && uv run pytest -v

# Frontend lint, unit tests, typecheck & production build
cd apps/web && npm run lint && npm run test && npx tsc --noEmit && npm run build

# End-to-end Playwright suite (starts temporary PG16 + FastAPI + Vite preview automatically if DATABASE_URL unset)
bash scripts/run_task13_e2e.sh
```

## Documentation

- [Task 13 Authentication, Authorization & Access Control Architecture](docs/TASK_13_AUTHENTICATION_AUTHORIZATION_ARCHITECTURE.md)
- [Task 12 Release Readiness & Architecture Summary](docs/TASK_12_INTEGRATION_HARDENING_RELEASE_READINESS.md)
- [Pipelines Usage Guide](docs/PIPELINES_USAGE.md)
- [API Configuration & Encryption Reference](apps/api/README.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
- [Changelog](CHANGELOG.md)

## License

DataBridge is open-source software licensed under the [MIT License](LICENSE).
