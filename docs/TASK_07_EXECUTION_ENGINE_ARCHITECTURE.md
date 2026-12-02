# DataBridge — Stage 5 / Task 07: Execution Engine Architecture (Extended in Task 08)

## Overview

Task 07 adds the bounded **Extract, Transform, Load (ETL)** execution engine, durable PostgreSQL run ledger (`sync_runs`), manual execution REST APIs, and frontend execution/monitoring workflows on top of the Task 04 Connections, Task 05 Schema Discovery & Mapping, and Task 06 Pipeline Definition layers. Task 08 extends this engine with persisted incremental sync cursors (`0007_incremental_sync_cursors.sql`); see [`TASK_08_INCREMENTAL_SYNC_ARCHITECTURE.md`](./TASK_08_INCREMENTAL_SYNC_ARCHITECTURE.md).

---

## 1. Execution Scope & Connector Honesty Matrix

| Connector / Feature | Discovery & Mapping | Pipeline Validation (Task 06) | Runtime Execution (`executionImplemented` / `incrementalExecutionImplemented`) | Verification Scope |
|---|---|---|---|---|
| **PostgreSQL** (`PostgreSQL`) | Supported | Supported (Source & Dest) | **`true` / `true`** (Full & Incremental Extract & Write: `insert_only` fail/skip, `upsert`) | Unit tests, API tests, Live PostgreSQL 16 integration, Live Playwright Chrome E2E |
| **MongoDB** (`MongoDB`) | Supported | Supported (Source & Dest) | **`true` / `true`** (Full & Incremental Extract & Write: `insert_only` fail/skip, `upsert`; per-batch commit) | Unit tests, Live MongoDB 8.0.32 integration |
| **MySQL** (`MySQL`) | Supported | Supported (Source & Dest) | **`false` / `false`** (Blocked at execution trigger time with `422 CONNECTOR_EXECUTION_UNSUPPORTED`) | Extractor & Writer SQL builders (including incremental predicates) unit-tested with mocked PyMySQL cursor/connection only; live MySQL server unavailable in environment |
| **REST API** (`REST API`) | Supported | Source only | **`false` / `false`** (`422 CONNECTOR_EXECUTION_UNSUPPORTED`) | Explicitly out of Task 07–08 execution scope |
| **CSV / JSON** | Supported | Blocked for pipelines | **`false` / `false`** (`422 CONNECTOR_EXECUTION_UNSUPPORTED`) | File preview/schema connectors only |
| **Incremental Pipelines** | N/A | Definition & validation supported | **Supported on live-verified connectors (`PostgreSQL`, `MongoDB`)** (`timestamp` & `monotonic_id` cursors) | Task 08 implemented & live-verified; mid-run checkpoints/resume deferred to Task 09 |
| **Replace Dataset (`replace_dataset`)** | N/A | Blocked | Blocked | Deferred |
| **Scheduling, Queues, Retries, CDC** | N/A | Config fields stored on definitions | Not executed / Not implemented | Deferred |

---

## 2. Database Schema (`0006_create_sync_runs.sql`)

Table `sync_runs` (forward-only migration `0006`):
- `id UUID PRIMARY KEY`
- `pipeline_id UUID NOT NULL REFERENCES pipelines(id) ON DELETE RESTRICT`
- `pipeline_version`, `mapping_id`, `mapping_version`
- `trigger_type TEXT` (`'manual'` only)
- `status TEXT` (`'pending' | 'running' | 'completed' | 'failed' | 'cancelled'`)
- `sync_mode TEXT` (`'full' | 'incremental'` via Task 08 migration `0007`)
- Incremental audit columns added by `0007`: `cursor_strategy`, `cursor_field_path`, `cursor_before`, `cursor_after`, `cursor_advanced`
- `write_strategy TEXT` (`'insert_only' | 'upsert'`)
- `source_connection_id`, `source_object_key`, `destination_connection_id`, `destination_object_key`
- `execution_snapshot JSONB` (immutable, secret-free config/mapping/fingerprint snapshot captured at trigger time)
- Counters: `rows_extracted`, `rows_transformed`, `rows_inserted`, `rows_updated`, `rows_skipped`, `rows_failed`, `batches_completed`
- `duration_ms`, `error_code`, `error_message`, `error_phase`, `execution_metadata`, `cancel_requested_at`, `started_at`, `finished_at`, `created_at`, `updated_at`
- Partial unique concurrency guard: `uq_sync_runs_active_per_pipeline ON sync_runs (pipeline_id) WHERE status IN ('pending', 'running')` -> database-enforced single active run per pipeline (`409 PIPELINE_RUN_ALREADY_ACTIVE`).

---

## 3. Execution Runtime Pipeline

1. **Eligibility & Live Pre-Flight (`SyncExecutionService.trigger_run`):**
   - Rejects `archived` (`409 ARCHIVED_PIPELINE`), disabled (`409 PIPELINE_DISABLED`), non-`ready` (`409 PIPELINE_NOT_READY`), stale `expectedVersion` (`409 PIPELINE_VERSION_CONFLICT`).
   - Enforces `executionImplemented == True` (and `incrementalExecutionImplemented == True` for `incremental`) on both source & destination connectors (`422 CONNECTOR_EXECUTION_UNSUPPORTED` / `INCREMENTAL_EXECUTION_UNSUPPORTED`).
   - Re-evaluates `evaluate_pipeline_configuration(...)` against latest connections, schema fingerprints, and mappings (`409 PIPELINE_VALIDATION_FAILED`).
   - Compiles mapping rules via `compile_mapping_plan(...)` before persisting the run (`422 UNSUPPORTED_TRANSFORM`, `MISSING_REQUIRED_FIELD`, etc.).
   - Persists `pending` row with atomic concurrency lock and spawns supervised `asyncio.Task` (`202 Accepted`; optional `waitForCompletion: true` for deterministic synchronous calls).
2. **Streaming Extract -> Deterministic Transform -> Parameterized Batch Load:**
   - Decrypts source & destination credentials strictly inside async runtime scope and registers all secrets + usernames for redaction (`sanitize_error_message`), clearing references in `finally`.
   - Extracts bounded batches (`batchSize`):
     - `PostgreSQL`: `READ ONLY` transaction + named streaming cursor + `fetchmany(batchSize)`.
     - `MongoDB`: `AsyncMongoClient` cursor with `batch_size(batchSize)` and ObjectId string normalization.
     - `MySQL` (unit-tested only): PyMySQL `SSDictCursor` + `fetchmany(batchSize)`.
   - Applies allowlisted deterministic transforms (`trim`, `lowercase`, `lowercase_trim`, `uppercase`, `uppercase_trim`, `to_string`, `prefix_suffix`, `to_integer`, `to_number`, `to_boolean`, `default_if_null`, `coalesce_empty`) with strict canonical type coercion and non-nullable violation detection (`zero eval()`, zero expressions).
   - Writes bounded parameterized batches:
     - `PostgreSQL`: multi-row parameterized `INSERT INTO ... VALUES ...`, `ON CONFLICT DO NOTHING RETURNING 1`, or `ON CONFLICT (...) DO UPDATE SET ... RETURNING (xmax = 0) AS inserted` with configurable `commitPerBatch` (`True` vs single-tx `False` with rollback on failure).
     - `MongoDB`: `insert_many(..., ordered=True)` / `bulk_write` `UpdateOne(..., upsert=True)` returning exact inserted/matched-modified counts; always commits per batch (`supportsTransactionalWrites=False`).
3. **Failure, Cancellation, & Startup Recovery:**
   - Fail-closed batch semantics: transform errors, null violations, destination conflicts (`insert_only` `fail`), or timeouts immediately abort execution, roll back active uncommitted writes, record exact counters + `rowsFailed`, and persist sanitized `error_code`/`error_message`/`error_phase`.
   - `POST /api/v1/runs/{runId}/cancel`: cancels `pending` runs immediately (`status='cancelled'`), signals cooperative `asyncio.Event` on `running` runs to stop cleanly between phases/batches (`409 RUN_ALREADY_TERMINAL` if already terminal).
   - FastAPI lifespan startup invokes `recover_interrupted_runs()` (`PROCESS_INTERRUPTED`), and shutdown invokes `shutdown_active_runs()` to drain/cancel active tasks cleanly.

---

## 4. API Endpoints

- `GET /api/v1/runs/transforms` — List allowlisted deterministic transform presets (`TransformCatalogResponse`).
- `POST /api/v1/pipelines/{pipelineId}/runs` — Trigger a manual full-load run (`202 Accepted`, `SyncRunResponse`).
- `GET /api/v1/pipelines/{pipelineId}/runs` — Paginated run history ordered newest first (`SyncRunListResponse`).
- `GET /api/v1/runs/{runId}` — Detailed run status, counters, snapshot, and sanitized error (`SyncRunResponse`).
- `POST /api/v1/runs/{runId}/cancel` — Cooperative cancellation (`202 Accepted`, `SyncRunResponse`).

## 8. Task 09 & Task 10 Extensions

Durable batch checkpoints (`sync_checkpoints`), bounded transient retries (`syncConfig.maxRetries`), lease-protected recovery (`recover_interrupted_runs`), ambiguity fail-closed `intervention_required` state, and manual recovery endpoints (`GET /checkpoints`, `GET /reliability`, `POST /recover`) are documented in [TASK_09_RELIABILITY_CHECKPOINT_RETRY_RECOVERY_ARCHITECTURE.md](TASK_09_RELIABILITY_CHECKPOINT_RETRY_RECOVERY_ARCHITECTURE.md).

Task 10 structured execution logs (`sync_execution_logs`), phase timings, run detail timeline/metrics endpoints, global run filtering/search, aggregated metrics, and active-run-safe retention cleanup are documented in [TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md](TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md).
