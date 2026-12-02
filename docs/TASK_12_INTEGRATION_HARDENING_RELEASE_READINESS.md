# Task 12 — Integration, Hardening & Release Readiness Architecture

**Release:** `v0.1.0` (Stage 5 Final Delivery — Integration of Tasks 04–12)

## 1. End-to-End Architecture Summary

DataBridge operates as a two-tier web application backed by PostgreSQL 16 metadata persistence:

- **Backend & Embedded Execution/Scheduler Runtime (`apps/api`)**:
  - FastAPI application (`src/app/main.py`) with async `psycopg_pool.AsyncConnectionPool` (`src/app/db/pool.py`) and forward-only SQL migrations `0001`–`0012` (`src/app/db/migrations.py`, explicit CLI `python -m app.db.cli migrate|status`).
  - AES-256-GCM envelope credential encryption (`CREDENTIAL_ENCRYPTION_KEYS`, `CREDENTIAL_ACTIVE_KEY_ID`, `src/app/services/credential_encryption.py`).
  - Connector testing, SSRF-hardened HTTP probing (`src/app/services/testers/ssrf.py`), and schema discovery (`src/app/services/discovery/`).
  - Mapping validation and transform compilation (`direct`, `constant`, `trim`, `lowercase`, `uppercase`, `cast`).
  - Bounded batch execution engine (`src/app/services/execution/service.py`) with cursor persistence, durable checkpoints (`sync_checkpoints`), exponential-backoff retries, crash recovery, and background execution lease renewal.
  - Automated scheduler (`src/app/services/scheduling/service.py`) supporting interval and `croniter` expressions, `worker_instances` heartbeats, `FOR UPDATE SKIP LOCKED` dispatching, and PostgreSQL advisory-locked global concurrency admission (`GLOBAL_ADMISSION_LOCK_KEY = 842011001`).
  - Observability repository (`sync_execution_logs`) with secret/username sanitization and dry-run/confirmed retention cleanup.
- **Frontend SPA (`apps/web`)**:
  - React 19 + TypeScript + Vite 8 + Tailwind CSS v4 application using `React.lazy()` + `<Suspense>` route code splitting across Dashboard, Connections, Data Explorer, Mapping Studio, Pipelines, Schedules, Run Monitoring, Run Detail, and Settings & Diagnostics.
  - Zero mock data modules or placeholder routes; 100% wired to `/api/v1/*` and `/health/*`.

## 2. Database Schema & Hardening Additions (`0012_execution_hardening_and_ownership.sql`)

Building on migrations `0001`–`0011`:

- **`worker_instances`**: Tracks active API/scheduler runtimes (`instance_id UUID PRIMARY KEY`, `started_at`, `last_heartbeat_at`, `expires_at`, `status`). Registered on lifespan startup, heartbeated in scheduler ticks, and transitioned to `stopped` on graceful shutdown.
- **`sync_runs.owner_instance_id UUID NULL`** (+ partial index `idx_sync_runs_owner_status`): Records which runtime instance created/claimed a `pending` or `running` run.
- **Migration Advisory Lock (`MIGRATION_ADVISORY_LOCK_KEY = 842012001`)**: `MigrationRunner.apply_pending()` acquires a PostgreSQL session advisory lock prior to evaluating and applying pending `.sql` files, making concurrent multi-process migration runs deterministic.
- **Worker Lease Fencing**:
  - `SyncRunRepository` state mutations (`mark_running`, `update_progress`, `renew_execution_lease`, `mark_retrying`, `mark_intervention_required`, `finalize_run`, `update_resumed_state`) and `SyncCheckpointRepository` guarded mutations (`insert_checkpoint`, `reopen_for_replay`, `mark_committed`) enforce both `recovery_claim_id` equality and `recovery_lease_expires_at >= NOW()`.
  - `SyncExecutionService._lease_renewal_loop()` periodically extends `recovery_lease_expires_at` independently of batch completion during long extractions or writes; if renewal returns `False`, execution aborts cleanly via `_StaleWorkerLeaseSignal`.
  - `PostgresDestinationWriter.open_session()` isolates driver connection/transaction errors so caller signals (`DatabaseConflictError("STALE_RECOVERY_CLAIM")`, `_RunCancelledSignal`, metadata errors) propagate cleanly without being wrapped into generic connection errors.
  - `PipelineService.disable_pipeline()` and `archive_pipeline()` update pipeline lifecycle and schedule flags atomically under `pg_advisory_xact_lock(GLOBAL_ADMISSION_LOCK_KEY)`.

## 3. Connector Capability Matrix (`v0.1.0`)

| Connector | Test Connection | Schema Discovery | Full Extract / Write | Incremental (`timestamp` / `monotonic_id`) | Runtime Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| PostgreSQL | Yes | Yes | Yes / Yes (`insert_only`, `upsert`) | Yes | Supported & live-verified on PG 16 |
| MongoDB | Yes | Yes | Yes / Yes (`insert_only`, `upsert`, per-batch) | Yes | Supported & live-verified on MongoDB 8 |
| MySQL | Yes | Yes | Blocked at runtime | Blocked at runtime | Unit-tested extractor/writer; `executionImplemented=false` (no live MySQL instance in test environment) |
| REST API | Yes (SSRF-pinned) | Yes | Read-only discovery only | Unsupported | Blocked at runtime (`executionImplemented=false`) |
| CSV / JSON | Yes (transient) | Yes | Transient only | Unsupported | Blocked at runtime (`executionImplemented=false`) |

## 4. Configuration Reference

Key environment variables (`apps/api/.env.example`):

- `APP_ENV`, `API_HOST` (default `127.0.0.1`), `API_PORT` (`8000`), `LOG_LEVEL` (`INFO`), `ENABLE_API_DOCS` (`true` dev / `false` Compose prod)
- `CORS_ALLOWED_ORIGINS` (explicit allowed origins; never `*` in production)
- `DATABASE_URL` (optional for stateless connection testing; required for persistence, execution, scheduling)
- `CREDENTIAL_ENCRYPTION_KEYS` (JSON object mapping `key_id` -> 32-byte Base64 key; required whenever `DATABASE_URL` is set)
- `CREDENTIAL_ACTIVE_KEY_ID`
- `DATABASE_POOL_MIN_SIZE`, `DATABASE_POOL_MAX_SIZE`, `DATABASE_POOL_TIMEOUT_SECONDS`, `DATABASE_CONNECT_TIMEOUT_SECONDS`
- `SCHEDULER_ENABLED`, `SCHEDULER_POLL_INTERVAL_SECONDS`, `SCHEDULER_JOB_LEASE_SECONDS`, `SCHEDULER_LEASE_RENEWAL_INTERVAL_SECONDS`, `SCHEDULER_MAX_CONCURRENT_EXECUTIONS`, `SCHEDULER_MIN_INTERVAL_SECONDS`, `SCHEDULER_MAX_CATCHUP_OCCURRENCES`
- `EXECUTION_LOG_RETENTION_DAYS`, `EXECUTION_LOG_CLEANUP_BATCH_LIMIT`, `EXECUTION_LOG_MAX_CONTEXT_BYTES`, `EXECUTION_AUTO_RECOVERY_ON_STARTUP`

## 5. Benchmarks & Frontend Bundle Metrics

### Local PostgreSQL 16 -> PostgreSQL 16 Sync Throughput (`scripts/benchmark_sync.py`)

Measured with `batchSize=2000`, `upsert` (`conflictKeyFields=["id"]`), `commitPerBatch=true`:

| Dataset Rows | Status | Duration | Throughput | Batches | Dest Count | Peak `tracemalloc` | Process `ru_maxrss` |
| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | `completed` | 55 ms | 18,181.8 rows/s | 1 | 1,000 | 2.38 MiB | 109,608,960 bytes |
| 10,000 | `completed` | 444 ms | 22,522.5 rows/s | 5 | 10,000 | 4.33 MiB | 114,081,792 bytes |
| 100,000 | `completed` | 4,365 ms | 22,909.5 rows/s | 50 | 100,000 | 4.76 MiB | 115,081,216 bytes |

### Frontend Bundle Optimization (`apps/web/dist/assets`)

- Route code splitting via `React.lazy()` and `<Suspense>` reduced the initial entry JavaScript chunk from ~`823.61 kB` (`195.31 kB` gzip) down to `283.33 kB` (`90.06 kB` gzip) (`276.69 KiB` / `86.99 KiB` gzip).
- Total split output across 42 JS chunks + 1 CSS file is validated via `npm run build` (`vite build`).

## 6. Operations, Backup/Restore & Troubleshooting

- **Backup**: `DATABASE_URL="$DATABASE_URL" ./scripts/backup_metadata.sh ./backup.dump` (custom-format `pg_dump --no-owner --no-privileges`; excludes external DBs and `CREDENTIAL_ENCRYPTION_KEYS`).
- **Restore**: Stop DataBridge servers first, verify `SCHEDULER_ENABLED=false`, then run `DATABASE_URL="$TARGET_DATABASE_URL" SCHEDULER_ENABLED=false ./scripts/restore_metadata.sh ./backup.dump --yes-restore`. The restore script rejects databases with active client sessions, active `worker_instances`, or active `sync_runs`, and atomically neutralizes any restored `pending`/`running`/`retrying`/`recovering` runs to `intervention_required` (`processing` checkpoints to `ambiguous`, queued `scheduled_jobs` to `cancelled`) so restored runs never auto-trigger external writes without explicit operator authorization.
- **Restore Verification Boot**: Start the verification server with `SCHEDULER_ENABLED=false` and `EXECUTION_AUTO_RECOVERY_ON_STARTUP=false` plus the matching `CREDENTIAL_ENCRYPTION_KEYS`.
- **Execution Ownership & Delivery Guarantees (`v0.1.0`)**:
  - Supported topology: Single active `apps/api` instance (or failover standby / strictly coordinated multi-process instances sharing one PostgreSQL metadata DB with advisory admission control and lease fencing).
  - DataBridge **does not claim exactly-once delivery** across external systems: a PostgreSQL metadata lease cannot remotely cancel an already-transmitted external database query/transaction. Instead, workers fence subsequent batches, checkpoint commits, single-TX pre-commit transitions, and cursor advancement via `recovery_claim_id` + `recovery_lease_expires_at >= NOW()`, while recovery conservatively promotes `'processing'` checkpoints to `'ambiguous'` (`intervention_required`), requiring explicit operator review (`POST /api/v1/runs/{id}/recover`) rather than unsafe concurrent auto-replay.
  - Retention cleanup protects both active runs (`pending`, `running`, `retrying`, `recovering`) and unresolved `intervention_required` diagnostics.
- **Common Troubleshooting**:
  - `GLOBAL_CONCURRENCY_LIMIT_REACHED` (`409`): All `SCHEDULER_MAX_CONCURRENT_EXECUTIONS` active slots are occupied across manual/scheduled/recovered runs; wait for active runs to finish or tune the limit.
  - `STALE_RECOVERY_CLAIM`: Worker lost its lease due to expiry or external recovery takeover and intentionally aborted before overwriting newer state.
  - `DatabaseUnavailableError` on startup: Verify `DATABASE_URL` reachability and run `python -m app.db.cli migrate`.

## 7. Security Boundary & Known Limitations

1. **No Authentication / Multi-Tenant RBAC**: Suitable for trusted localhost or private VPC/SSO-proxied deployments; **not safe for direct unauthenticated public internet exposure**.
2. **Container Build Verification**: `apps/api/Dockerfile`, `apps/web/Dockerfile`, and `docker-compose.yml` were authored and YAML-validated, but Docker CLI is absent on the build host so live container image builds/runs remain pending on a Docker-enabled host or CI runner.
3. **Dependency Vulnerability Audit**: Outbound scans ran cleanly via `npm audit` and `uvx pip-audit` (`0` vulnerabilities across all 42 production npm dependencies and all production Python runtime dependencies; dev-only findings: `cross-spawn 7.0.6` via `eslint` and `pytest 8.4.2` / `CVE-2025-71176`).
4. **Placeholder Workspaces**: `apps/worker` and `packages/shared` remain empty workspace directories in `v0.1.0`; scheduling and execution live in `apps/api`.

## 8. Release Notes Draft (`v0.1.0`)

Initial open-source release of DataBridge delivering end-to-end PostgreSQL & MongoDB synchronization, AES-256-GCM credential protection, SSRF-hardened REST/file/SQL discovery, deterministic mapping validation, checkpointed retries, lease-fenced multi-process crash recovery, automated interval/cron scheduling, live monitoring & log retention UI, backup/restore tooling, CI workflow, and Docker Compose packaging.

## 9. Persistent Verification Checklist (`Task 12 Final Release Verification`)

- [x] **Restore Safety (`scripts/restore_metadata.sh`, `config.py`, `main.py`)**: Verified pre-restore refusal on `SCHEDULER_ENABLED=true`, open DB sessions (`ACTIVE_DB_SESSIONS`), active `worker_instances`, and active `sync_runs`; post-restore transition of non-terminal `sync_runs` to `intervention_required` (`RESTORE_INTERVENTION_REQUIRED`), `processing` checkpoints to `ambiguous`, and queued `scheduled_execution_jobs` to `cancelled`; `EXECUTION_AUTO_RECOVERY_ON_STARTUP=false` guard; separation of `CREDENTIAL_ENCRYPTION_KEYS`; wrong-key failure & valid-key decryption/resume (`test_live_postgresql_16_task12_restore_safety_and_startup_isolation`).
- [x] **Retention Safety (`execution_logs.py`)**: Verified `_COUNT_ELIGIBLE_RETENTION_SQL`, `_COUNT_PROTECTED_ACTIVE_SQL`, and `_DELETE_RETENTION_BATCH_SQL` preserve both active runs and unresolved `intervention_required` runs while deleting bounded batches from terminal runs (`test_live_postgresql_16_task12_retention_protects_intervention_required`).
- [x] **Execution Ownership & External Write Safety (`writers.py`, `service.py`)**: Verified independent `_lease_renewal_loop` during slow writes, `STALE_RECOVERY_CLAIM` fencing of checkpoints/subsequent batches/cursors when a lease lapses mid-flight, conservative promotion to `ambiguous` (`intervention_required`), single-TX pre-commit lease check rolling back stale destination transactions, and multi-process OS `SIGKILL` takeover (`test_live_postgresql_16_task12_write_inflight_renewal_and_singletx_rollback`, `test_live_postgresql_16_task12_multiprocess_execution_and_sigkill_recovery`). Narrow supported topology documented explicitly without claiming exactly-once external delivery.
- [x] **Fresh Installation & Migration Upgrades**: Verified isolated clean directory `uv sync --frozen --offline` + `npm ci --offline` + `vite build`, empty DB -> `0012`, repeated `migrate` idempotency, concurrent CLI `migrate` locking, and upgrades from `0009`, `0010`, and `0011` -> `0012` preserving connections/credentials/mappings/pipelines/runs (`test_live_postgresql_16_task12_migration_upgrades_preserve_records`).
- [x] **Release Documentation & Dependency Scans**: Verified install, config, troubleshooting, ops, backup/restore, security policy, capability matrix, v0.1.0 release notes, `npm audit`, and `pip-audit`.
- [ ] **Docker & Hosted GitHub Actions Runtime Execution (External / Host-Pending)**: Authoring and YAML parsing passed; container builds/compose runtime (`docker` missing on host) and hosted GitHub Actions execution (requires remote push) remain pending external checks.
- [x] **Final Regression**: Re-run full Ruff, full pytest (live PostgreSQL 16 + MongoDB 8), ESLint, frontend tests, TypeScript check, Vite build, and Task 12 browser E2E after all edits.
