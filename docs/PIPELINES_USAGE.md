# DataBridge Pipeline Management — Operator & Developer Guide

**Task Scope:** Stage 5 / Tasks 06–11 — Pipeline Definition, Execution Engine, Incremental Sync, Reliability, Observability & Scheduling  
**Status:** Active (PostgreSQL 16 + MongoDB 8.0 + FastAPI + React UI). Manual and scheduled (`interval` / `cron`) full-load and incremental execution with checkpoints, retries, recovery, monitoring logs/metrics, and durable `sync_runs` tracking are active for live-verified connectors (`PostgreSQL`, `MongoDB`). Distributed queue brokers (`Redis`/`Celery`), DAGs/chaining, CDC, and live MySQL/REST/file execution remain deferred.

---

## 1. Pipeline Domain Model & Configuration Fields

A pipeline links a saved source connection/object and destination connection/object through a validated field mapping, along with sync and write policies.

| Field | Constraints & Semantics |
| --- | --- |
| `id` | Server-generated UUID |
| `name` | Required, 1–120 characters, case-insensitively unique (`uq_pipelines_lower_name`) |
| `description` | Optional, max 500 characters |
| `sourceConnectionId`, `sourceObjectKey` | Saved source connection UUID + qualified object key (e.g. `public.customers`) |
| `destinationConnectionId`, `destinationObjectKey` | Saved destination connection UUID + qualified object key (e.g. `dw.customers`) |
| `mappingId` | Saved mapping UUID whose endpoints and object keys match the pipeline |
| `syncMode` | `'full'` or `'incremental'` |
| `syncConfig` | `batchSize` (`1..5000`, default `500`), `batchTimeoutSeconds` (`>0..300`, default `30`), `maxRetries` (`0..5`, default `0`), and for incremental mode: `cursorFieldPath`, `cursorStrategy` (`'timestamp' \| 'monotonic_id'`), `lookbackWindowSeconds` (`0..86400`), `initialCursorValue` |
| `writeStrategy` | `'upsert'` or `'insert_only'` (`'replace_dataset'` is deferred in v1) |
| `writeConfig` | `conflictKeyFields` (non-empty for `'upsert'`, empty for `'insert_only'`), `conflictBehavior` (`'fail' \| 'skip'`), `commitPerBatch` (`bool`) |
| `status` | Server-controlled: `'draft' \| 'ready' \| 'invalid' \| 'disabled' \| 'archived'` |
| `isEnabled` | Server-controlled operator flag (`false` when `disabled` or `archived`) |
| `pipelineVersion` | Monotonically increasing integer starting at `1` for optimistic locking |
| `validationSummary` | Authoritative backend validation summary (`isValid`, `errorCount`, `warningCount`, `issues`, `validatedAt`) |

---

## 2. API Routes (`/api/v1/pipelines`)

| Method & Endpoint | Behavior |
| --- | --- |
| `GET /api/v1/pipelines/capabilities` | Returns authoritative capability descriptors across all 6 connectors (`executionImplemented=true` for live-tested PostgreSQL & MongoDB; `false` for MySQL/REST/CSV/JSON). |
| `POST /api/v1/pipelines` | Creates a new pipeline in `'draft'` state (`pipelineVersion=1`). Verifies connections and mapping alignment (`404`, `409 DUPLICATE_PIPELINE`, `422 MAPPING_PIPELINE_MISMATCH`). |
| `GET /api/v1/pipelines` | Lists enriched pipelines with filters (`q`, `sourceConnectionId`, `destinationConnectionId`, `mappingId`, `status`, `isEnabled`, `includeArchived`, `limit`, `offset`). Archived pipelines are excluded unless `includeArchived=true` or `status=archived`. |
| `GET /api/v1/pipelines/{pipeline_id}` | Returns enriched configuration, safe connection summaries, mapping summary, live `driftStatus`, and validation summary. |
| `PUT /api/v1/pipelines/{pipeline_id}` | True partial update preserving omitted fields and preserving `disabled` state; resets active status to `'draft'` and clears stale validation snapshots; enforces `expectedVersion` (`409 PIPELINE_VERSION_CONFLICT`). Rejects `archived` pipelines (`409 ARCHIVED_PIPELINE`). |
| `POST /api/v1/pipelines/{pipeline_id}/validate` | Runs authoritative backend validation (zero external connector calls). Persists `ready`, `invalid`, or keeps `disabled`. Protects against concurrent updates (`409 PIPELINE_VERSION_CONFLICT`). |
| `POST /api/v1/pipelines/{pipeline_id}/enable` | Verifies validation succeeds; transitions valid `disabled` pipelines to `'draft'` requiring explicit validation. Rejects `'invalid'` or failing configs (`422 INVALID_PIPELINE_CONFIG`). |
| `POST /api/v1/pipelines/{pipeline_id}/disable` | Transitions an active pipeline to `status='disabled'`, `isEnabled=false`. |
| `POST /api/v1/pipelines/{pipeline_id}/archive` | Permanently retires pipeline to `status='archived'`, `isEnabled=false`, `archivedAt=NOW()`. |
| `DELETE /api/v1/pipelines/{pipeline_id}` | Non-destructively archives the pipeline to preserve future run-history auditability and referential constraints. |

---

## 3. Sync Modes, Write Strategies & Connector Capabilities

- **Full Sync:** Must not specify incremental cursor fields or lookback settings.
- **Incremental Sync:**
  - `timestamp`: requires a source field with canonical type `datetime` or `date` and optional ISO-8601 `initialCursorValue`. Lookback window (`> 0`s) requires idempotent `upsert` or `insert_only` with `conflictBehavior='skip'` on a unique destination key.
  - `monotonic_id`: requires canonical type `integer` or `number` (`lookbackWindowSeconds` must be `0`) and finite numeric `initialCursorValue`.
- **Upsert:** Requires at least one destination conflict key field that exists in the destination schema, is targeted by a rule in the mapping, and is backed by a `primaryKey`, `uniqueKey`, or MongoDB `_id`.
- **Insert-Only:** Disallows `conflictKeyFields`; warns when paired with `full` sync without unique deduplication (`INSERT_ONLY_DUPLICATE_RISK`).
- **Connector Limitations (`GET /api/v1/pipelines/capabilities`):**
  - **PostgreSQL / MySQL:** Support discovery, read, write (`insert_only`, `upsert`), `timestamp` & `monotonic_id` cursors, and batch transactions. SQL `view`s cannot be destination targets (`DESTINATION_OBJECT_READ_ONLY`).
  - **MongoDB:** Supports discovery, read, write (`insert_only`, `upsert`), cursors, and `_id`/unique conflict keys; `supportsTransactionalWrites=false`.
  - **REST API:** Read-capable for discovery (`canExtractData=true`); destination writes (`canWriteData=false`) and incremental cursors are not supported in v1.
  - **CSV / JSON:** Schema discovery uses transient file uploads only (`canExtractData=false`, `canWriteData=false`).

---

## 4. State Transitions, Version Conflicts & Archival

- **Draft -> Ready / Invalid:** Only backend `POST /validate` promotes a pipeline to `ready` (when `isEnabled=true` and `errorCount=0`).
- **Editing (`PUT`):** Active `ready`/`invalid` pipelines revert to `draft` and increment `pipelineVersion`; `disabled` pipelines stay `disabled` while incrementing `pipelineVersion`. Stale `expectedVersion` values return `409 PIPELINE_VERSION_CONFLICT` with **Reload Latest Version** recovery in the UI.
- **Mapping / Schema Changes:** Updating or failing validation on a referenced mapping automatically downgrades `ready` pipelines to `draft`; schema rediscovery surfaces live drift via `driftStatus` and fails validation cleanly (`SOURCE_SCHEMA_DRIFT_DETECTED` / `DESTINATION_SCHEMA_DRIFT_DETECTED`).
- **Archive Behavior:** Archived pipelines are permanently immutable (`409 ARCHIVED_PIPELINE` on edit, enable, disable, validate, or re-archive). Referenced connections and mappings remain protected by `ON DELETE RESTRICT` (`409 CONNECTION_IN_USE` / `409 MAPPING_IN_USE`).

---

## 5. How to Create and Validate a Pipeline in the UI

1. Create and test source/destination connections in **Connections** (`/connections`).
2. Discover source and destination schemas in **Data Explorer** (`/data-explorer`).
3. Create and validate a matching field mapping in **Mapping Studio** (`/mapping-studio`).
4. Navigate to **Pipelines** (`/pipelines`) -> **New Pipeline** (`/pipelines/new`):
   - **Step A:** Enter pipeline name and optional description.
   - **Step B & C:** Choose source & destination connections and discovered objects; inspect connector capabilities.
   - **Step D:** Attach a matching mapping (or follow the link to Mapping Studio).
   - **Step E:** Configure `Full` or `Incremental` sync mode, batch bounds, and `Upsert` or `Insert Only` write strategy.
   - **Step F:** Click **Save as Draft** or **Save & Validate** to inspect backend-authoritative readiness and remediation issues.

---

## 6. Manual Execution, Incremental Cursors & Run Monitoring (Tasks 07 & 08)

### Execution Eligibility & Triggering
- **`full`** and **`incremental`** sync pipelines in **`ready`** status with **`isEnabled=true`** and live-verified connectors (`PostgreSQL` or `MongoDB`, where both `executionImplemented=true` and `incrementalExecutionImplemented=true`) can execute.
- Archived (`409 ARCHIVED_PIPELINE`), disabled (`409 PIPELINE_DISABLED`), unvalidated (`409 PIPELINE_NOT_READY`), cursor-config-mismatched incremental (`409 CURSOR_CONFIGURATION_MISMATCH`), and unverified connectors (`422 CONNECTOR_EXECUTION_UNSUPPORTED`, including MySQL when no live MySQL server is verified) are blocked.
- At most one active run (`status IN ('pending', 'running')`) is permitted per pipeline (`409 PIPELINE_RUN_ALREADY_ACTIVE`, backed by `uq_sync_runs_active_per_pipeline`).

### Incremental Sync & Cursor Safety Semantics
- **`timestamp` Strategy:** Normalizes date/datetime values to UTC. Subsequent runs always filter with inclusive **`>=`** `(lastCommittedCursor - lookbackWindowSeconds)` (even when lookback is `0`) and deterministic tie ordering (`(cursor_field, pk)` / `_id`) so tied records are never skipped. Requires idempotent `upsert` or unique-key `insert_only` (`skip`).
- **`monotonic_id` Strategy:** Requires non-nullable `integer` or `number` (`Decimal`) cursor fields (`NULLABLE_MONOTONIC_CURSOR_UNSUPPORTED` error otherwise). First run starts at `>= initialCursorValue` (if configured) and subsequent runs filter strictly **`>`** `lastCommittedCursor`.
- **Failure & Cancellation Safety:** Cursor state advances monotonically only after all batches succeed inside a single PostgreSQL commit transaction (`_commit_incremental_completion`). Any extraction/transform/write error, `STALE_CURSOR_ADVANCEMENT`, or cooperative cancellation leaves `lastCommittedCursor` untouched.
- **Configuration Mismatch & Reset:** Changing stream, mapping, cursor, or write settings preserves existing cursor state but blocks incremental runs (`409 CURSOR_CONFIGURATION_MISMATCH`) until reverted or explicitly reset via `POST /api/v1/pipelines/{pipeline_id}/cursor/reset` (audited via `resetCount`).

### Run & Cursor API Routes
- `POST /api/v1/pipelines/{pipeline_id}/runs` — Snapshots config, compiles allowlisted mapping plan, resolves incremental extraction window (when `syncMode='incremental'`), creates a `pending` `sync_runs` record (`202 Accepted`), and launches supervised async execution.
- `GET /api/v1/pipelines/{pipeline_id}/cursor` & `POST /api/v1/pipelines/{pipeline_id}/cursor/reset` — Inspect persisted cursor watermark, config match state, and reset history, or deliberately clear cursor state for re-syncing.
- `GET /api/v1/pipelines/{pipeline_id}/runs` & `GET /api/v1/runs/{run_id}` — Paginated run history and detail view including `syncMode`, `cursorStrategy`, `cursorFieldPath`, `cursorBefore`, `cursorAfter`, `cursorAdvanced`, counters, snapshot, and sanitized error (`code`, `message`, `phase`).
- `POST /api/v1/runs/{run_id}/cancel` — Cancels `pending` runs immediately or sets cooperative stop signal on `running` runs (`409 RUN_ALREADY_TERMINAL` if already finished).
- `GET /api/v1/runs/transforms` — Catalog of the 12 allowlisted deterministic presets (`trim`, `lowercase`, `lowercase_trim`, `uppercase`, `uppercase_trim`, `to_string`, `prefix_suffix`, `to_integer`, `to_number`, `to_boolean`, `default_if_null`, `coalesce_empty`).

### UI Execution Workflow
1. Open a validated **Ready** & **Enabled** `full` or `incremental` pipeline in **Pipelines** (`/pipelines`) or click **View** to open `/pipelines/{id}`.
2. For incremental pipelines, inspect **Incremental Cursor State** (`lastCommittedCursor`, reset count, config alignment, and **Reset Cursor…** dialog when re-syncing after edits).
3. Click **Run** / **Run Pipeline** to review the confirmation modal (topology, sync mode, incremental cursor window vs first/subsequent mode, batch size, commit mode, and real-write warning), then confirm **Start Manual Run**.
4. Watch live-polled status transitions (`pending` -> `running` -> `completed` / `failed` / `cancelled`) and per-run cursor progression (`cursorBefore -> cursorAfter`) in **Execution Runs** or open **Run Details** (`/runs/{runId}`).

---

## 7. Security & Scope Boundaries

- **Secret Separation:** Pipeline definitions, cursor states, snapshots, API errors, logs, and browser state never contain decrypted credentials or raw DB URIs. Decryption occurs strictly inside `SyncExecutionService._execute_run_task` with prompt cleanup and token redaction across both source and destination secrets/usernames.
- **SQL & Input Safety:** Parameterized queries via psycopg3 / pymongo / quoted validated identifiers (`INVALID_IDENTIFIER` / `INVALID_OBJECT_IDENTIFIER`), zero `eval()`/expression execution, `extra="forbid"` + `hide_input_in_errors=True`, and sanitized `RequestValidationError` responses.
- **Browser Storage:** Pipeline, cursor, and run states never use `localStorage` or `sessionStorage`.
- **Authentication & RBAC:** All pipeline, execution, cursor, monitoring, and schedule endpoints enforce server-side session authentication, CSRF protection, and role permissions (`viewer` read-only; `operator` schema discovery, mappings, pipelines, run execution/cancellation, and schedules; `admin` adding connections/credentials, ambiguous-write intervention recovery, cursor resets, log retention cleanup, user administration, and security audit review). DataBridge does not implement multi-tenant workspace isolation.
- **Task 09 Reliability Usage:**
  - Configure transient automatic retries per pipeline in the Pipeline Editor (`Max Retries`, `0–5`, stored under `syncConfig.maxRetries`).
  - Inspect per-batch checkpoints, idempotency classification (`idempotencyMode`, `replaySafe`), retry attempts, and recovery leases on the Run Detail page (`/runs/:runId`).
  - When a run pauses in `Intervention Required` after an ambiguous write:
    - If `replaySafe` is `true` (e.g., `upsert` or `insert_only` with `skip` on PK/Unique key), click **Resume Safe Replay** (`POST /api/v1/runs/{runId}/recover` with `action="resume"`).
    - If `replaySafe` is `false` (e.g., `insert_only` with `conflictBehavior="fail"`), safe automated replay is disabled by the backend (`409 UNSAFE_RECOVERY_REPLAY`); verify the destination table manually and click **Abort Intervention** (`action="abort"`).
- **Task 10 Monitoring, Logs, Metrics & Retention Usage:**
  - Open **Run Monitor** (`/runs` or **Activity Logs** `/activity-logs`) from the sidebar to view global KPI metrics, status distribution, trend charts, connector flow breakdowns, and filtered/sorted/paginated run history across all pipelines.
  - Open any Pipeline Detail page (`/pipelines/:pipelineId`) to review the **Pipeline Monitoring Metrics** card (success rate, P95 duration, rows committed, throughput, retry/recovery totals) across `24h`, `7d`, or `30d` windows.
  - Open any Run Detail page (`/runs/:runId`) and switch across **Overview**, **Metrics & Timing**, **Timeline**, **Structured Logs** (filter by severity, event code, or substring with expandable sanitized JSON context), and **Checkpoints**.
  - Manage log retention safely from **Run Monitor -> Log Retention** (`POST /api/v1/monitoring/logs/retention`): preview eligible rows (`dryRun=true`) before deleting expired completed-run logs in bounded batches (`batchLimit` 100–50,000); active runs are always protected.
- **Task 11 Scheduling & Background Execution Usage:**
  - Open any ready pipeline (`/pipelines/:pipelineId`) and use the **Pipeline Schedule** panel to configure an **Interval** (`minutes | hours | days`) or 5-field **Cron** schedule, choose an **IANA Timezone**, select a **Misfire Policy** (`skip_missed` or `run_once_if_missed`), preview the next 5 authoritative UTC + local occurrences (`POST /api/v1/schedules/preview`), and save or toggle `Enable` / `Disable`.
  - Visit **Schedules** (`/schedules`) in the sidebar to monitor scheduler worker & database health (`GET /api/v1/scheduler/status`, including stale-heartbeat `WORKER_HEARTBEAT_STALE` detection), inspect enabled schedules, toggle pause/resume, and review durable occurrence jobs (`dispatched`, `skipped`, `cancelled`, `failed`).
  - Under `skip_if_running`, overlapping scheduled occurrences cleanly skip when an active run or unresolved `intervention_required` run exists on the pipeline; manual triggers hitting the configured global concurrency bound return `409 GLOBAL_CONCURRENCY_LIMIT_REACHED`.
  - Filter **Runs & Monitoring** (`/runs`) by **Trigger** (`Scheduled` vs `Manual`) to audit automated runs, `SCHEDULE_TRIGGERED` logs, and average dispatch delay metrics.
- **Deferred Scope:** Distributed worker queues/brokers (`Redis`/`RabbitMQ`/`Celery`), DAG pipeline chaining/dependencies, webhook/event triggers, alerting integrations, multi-tenant SaaS workspaces, `replace_dataset`, streaming/CDC, and live MySQL/REST/file execution.
