# DataBridge — Stage 5 / Task 06: Pipeline Definition & Sync Configuration Architecture

**Status:** Implemented — Task 06 Definition, Validation, Persistence & UI Complete (Execution Engine Deferred to Task 07)
**Date:** 2026-11-28  
**Scope:** Repository audit of Task 01–05 foundations and complete architectural specification for Pipeline Definitions, Sync Modes, Write Strategies, State Machines, Validation, Persistence, APIs, Frontend UX, and Security Boundaries. **No application code, migrations, APIs, or UI are implemented in this step.**

---

## 1. Existing Architecture Audit

Direct inspection of the repository at `/Users/vishal/Downloads/databridge` establishes the exact implemented foundation as of the completion of Task 05:

### 1.1 Backend Platform & Lifecycle (`apps/api`)
- **Runtime & Stack (`apps/api/pyproject.toml`):** Python `>=3.12`, FastAPI, Pydantic v2, `psycopg[binary]>=3.2.0`, `psycopg-pool>=3.2.0`, `pymysql>=1.1.0`, `pymongo>=4.10.0`, `dnspython>=2.6.0`, `httpx`, `cryptography>=43.0.0`, `uvicorn`, `pytest`, `ruff` (line length `100`, rules `E, F, I, B, UP, S`). **No task queue, Celery/BullMQ/Redis worker, or YAML parser is installed.**
- **Application Factory & Guards (`apps/api/src/app/main.py`):** `create_app(...)` wires settings (`Settings` in `apps/api/src/app/core/config.py`), structured logging with `SensitiveDataFilter` (`apps/api/src/app/core/logging.py`), CORS middleware, `RequestSizeLimitMiddleware` (default `524_288` bytes on `POST/PUT/PATCH`), domain/validation/database/credential exception handlers (`apps/api/src/app/core/errors.py`), and routers: `health_router` (`/health`, `/health/db`), `connections_router` (`/api/v1/connections`), `schemas_router` (`/api/v1/connections/{id}/discover|schema|objects`), and `mappings_router` (`/api/v1/mappings`).
- **Database Pool & Transactions (`apps/api/src/app/db/pool.py`, `errors.py`, `repositories/base.py`):** `DatabaseManager` manages a `psycopg_pool.AsyncConnectionPool` with `check_connection` health checks and short-lived `connection()` / `transaction()` context managers. Driver exceptions map safely via `translate_db_error()` into `DatabaseError`, `DatabaseConflictError`, `DatabaseConstraintError`, `DatabaseTimeoutError`, and `DatabaseUnavailableError` without exposing DSNs, SQL, or credentials.
- **Forward-Only SQL Migrations (`apps/api/src/app/db/migrations.py`, `apps/api/migrations/`):** Explicit SQL migrations tracked in `schema_migrations`:
  - `0001_baseline.sql` — `schema_migrations` baseline.
  - `0002_create_connections_and_credentials.sql` — `connections` (`endpoint`, secret-free JSONB `config`, `status` in `('Connected', 'Disconnected', 'Error')`, `last_tested_at`, `last_successful_sync`, `sync_frequency`) and `connection_credentials` (`connection_id` PK/FK `ON DELETE CASCADE`, `ciphertext`, `nonce`, `key_id`, `algorithm='AES-256-GCM'`, `format_version`).
  - `0003_create_discovered_schemas.sql` — `discovered_schemas` (`connection_id UNIQUE`, `ON DELETE CASCADE`, `schema_fingerprint` SHA-256, `discovery_status`, `discovery_source`), `schema_objects` (`UNIQUE (discovered_schema_id, object_key)`), and `schema_fields` (`UNIQUE (schema_object_id, field_path)`).
  - `0004_create_mappings.sql` — `mappings` (`source_connection_id` / `destination_connection_id` FK `ON DELETE RESTRICT`, `status` in `('draft', 'valid', 'invalid')`, `mapping_version`, fingerprints, `validation_summary` JSONB) and `mapping_rules` (`mapping_id` FK `ON DELETE CASCADE`, `uq_mapping_rules_destination`, `uq_mapping_rules_ordinal`, `ck_mapping_rules_shape`).

### 1.2 Connections, Discovery, Mapping & Concurrency Foundations
- **Credential Encryption (`apps/api/src/app/services/credential_encryption.py`, `repositories/credentials.py`, `services/connection_service.py`):** Credentials are stored encrypted in `connection_credentials` using AES-256-GCM with rotating key IDs (`CREDENTIAL_ENCRYPTION_KEYS`, `CREDENTIAL_ACTIVE_KEY_ID`). Plaintext secrets exist strictly in memory during connection tests or discovery.
- **Schema Discovery (`apps/api/src/app/services/discovery/`):** `SchemaDiscoveryService` coordinates connector-specific discoverers (`PostgreSQL`, `MySQL`, `MongoDB`, `REST API`, `CSV`, `JSON`). External network/catalog discovery runs **outside** database transactions under bounded `asyncio.timeout(schema_discovery_timeout_seconds)`, bounded object (`250`) and field (`500`) caps, SSRF protections (`SsrfSafeHttpTransport` in `services/testers/ssrf.py`), and transient `fileContent` limits (`262_144` bytes). `SchemaRepository.replace_snapshot` replaces the connection's latest snapshot atomically; therefore **`schema_objects.id` UUIDs rotate on every re-discovery**.
- **Mapping CRUD & Validation (`apps/api/src/app/services/mappings.py`, `mapping_validation.py`, `repositories/mappings.py`, `schemas/mappings.py`):**
  - `MappingService` never accesses `connection_credentials` or decryption services.
  - Supports `direct`, `constant` (arbitrary safe JSON), and structural non-executable `transform` (`TransformReference`) rules.
  - `MappingRepository` uses `SELECT ... FOR UPDATE` and optimistic version checking (`expectedVersion` / `expected_mapping_version` raising `409 MAPPING_VERSION_CONFLICT`) on both `PUT` and `POST /api/v1/mappings/{id}/validate`.
  - `validate_mapping_definition` deterministically evaluates canonical type compatibility (`13` canonical types), required/nullable/default/generated destination fields, duplicate targets, rule shapes, and per-side schema drift (`sourceDriftDetected`, `destinationDriftDetected`).

### 1.3 Frontend & Product Architecture (`apps/web`)
- **Stack (`apps/web/package.json`):** React `19.3`, TypeScript, Vite, Tailwind CSS v4, `react-router-dom` v7, `lucide-react`. Native Node `node --test` tests verify services and pure helpers.
- **Implemented Live Pages (`apps/web/src/App.tsx`, `pages/`):**
  - `/connections` (`ConnectionsPage.tsx`) — Persistent connection CRUD and saved testing (`connectionService.ts`).
  - `/data-explorer` (`DataExplorerPage.tsx`) — Live schema discovery triggers, transient CSV/JSON upload, REST mode selection, object browser, and field inspector (`schemaService.ts`).
  - `/mapping-studio` (`MappingStudioPage.tsx`) — Mapping list, filtering, pagination, dual-side object/field selection, rule composer (`Direct`, `Constant`, `Transform Ref`), Up/Down rule reordering, partial `PUT` saving, optimistic conflict recovery, and authoritative validation inspection (`mappingService.ts`).
- **Remaining Placeholders / Mock Surfaces:**
  - `/`, `/sync-jobs`, `/sync-jobs/new`, `/sync-jobs/:jobId` (`DashboardPage.tsx`, `SyncJobDetailPage.tsx`, `PlaceholderPage.tsx`) still render static mock data from `MOCK_DASHBOARD_BY_WORKSPACE` or placeholder cards.
- **Auth & Isolation Reality:** **Neither backend nor frontend currently implements user authentication, RBAC, or multi-tenant workspace isolation.** FastAPI explicitly notes that routes require deployment behind an authenticated access-control boundary.

---

## 2. Pipeline Domain Model

A **Pipeline** (`PipelineConfiguration`) represents a persistent, versioned configuration linking a source `(connection, object)` and destination `(connection, object)` via a validated `Mapping`, together with explicit sync behavior (`syncMode`, `syncConfig`), destination write semantics (`writeStrategy`, `writeConfig`), operational controls (`status`, `isEnabled`), and optimistic concurrency control (`pipelineVersion`).

### 2.1 Core Entity Fields

| Field | Type | Constraints / Semantics |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `name` | `str` | Required, `1..120` chars, case-insensitively unique (`uq_pipelines_lower_name`) |
| `description` | `str \| None` | Optional, max `500` chars |
| `sourceConnectionId` | `UUID` | FK -> `connections.id` (`ON DELETE RESTRICT`) |
| `destinationConnectionId` | `UUID` | FK -> `connections.id` (`ON DELETE RESTRICT`) |
| `mappingId` | `UUID` | FK -> `mappings.id` (`ON DELETE RESTRICT`) |
| `sourceObjectKey` | `str` | Canonical qualified source object key (e.g. `public.customers`, `users.csv`, `GET /v1/orders`) |
| `destinationObjectKey` | `str` | Canonical qualified destination object key (e.g. `public.contacts`, `POST /v1/contacts`) |
| `syncMode` | `'full' \| 'incremental'` | Synchronization read strategy |
| `syncConfig` | `PipelineSyncConfig` | Mode-specific settings (batch size, timeout, cursor config when `incremental`) |
| `writeStrategy` | `'insert_only' \| 'upsert' \| 'replace_dataset'` | Destination mutation mode (`replace_dataset` disallowed in v1 creation/validation until implemented safely) |
| `writeConfig` | `PipelineWriteConfig` | Strategy-specific settings (e.g., `conflictKeyFields`, `conflictBehavior`, batch commit mode) |
| `status` | `'draft' \| 'ready' \| 'invalid' \| 'disabled' \| 'archived'` | Configuration readiness & lifecycle state |
| `isEnabled` | `bool` | Operator toggle (`true` by default on `draft`/`ready`; `false` when `disabled`) |
| `pipelineVersion` | `int` | Starts at `1`, monotonically incremented on every `PUT` (optimistic locking) |
| `lastValidatedMappingVersion` | `int \| None` | Version of `mappingId` at last successful pipeline validation |
| `lastValidatedSourceFingerprint` | `str \| None` | SHA-256 fingerprint captured/verified when pipeline was validated |
| `lastValidatedDestinationFingerprint` | `str \| None` | SHA-256 fingerprint captured/verified when pipeline was validated |
| `validationSummary` | `PipelineValidationSummary \| None` | Latest persisted pipeline validation report |
| `lastRunId` | `UUID \| None` | Convenience pointer to most recent `sync_runs.id` |
| `lastRunStatus` | `SyncRunStatus \| None` | Denormalized summary status of latest run |
| `lastSuccessfulSyncAt` | `datetime \| None` | UTC timestamp of latest completed run |
| `archivedAt` | `datetime \| None` | UTC timestamp when retired to `archived` |
| `createdAt`, `updatedAt` | `datetime` | UTC audit timestamps |

### 2.2 Object Reference Decision: Qualified `objectKey` vs `schema_objects.id`

**Recommendation: Store `(connection_id, object_key)` (`sourceObjectKey`, `destinationObjectKey`) as the authoritative reference, matching `mappings` (`0004_create_mappings.sql`), rather than a foreign key to `schema_objects.id`.**

**Reasoning:**
1. **Snapshot Rotation (`0003`):** `SchemaRepository.replace_snapshot` deletes the prior `discovered_schemas` row (cascading `schema_objects` and `schema_fields`) and inserts new rows with fresh UUIDs on every discovery run. A foreign key on `schema_objects.id` would either cascade-delete valid pipelines during routine re-discovery or block schema refreshes via `ON DELETE RESTRICT`.
2. **Consistency with `Mapping`:** Saved mappings already store `source_object_key` and `destination_object_key`, and `SchemaRepository.get_object_by_key(connection_id, object_key)` resolves the latest live `SchemaObjectResponse` deterministically by `(connection_id, object_key)`.
3. **Resilience + Drift Visibility:** Persisting `(connection_id, object_key)` alongside `lastValidatedSourceFingerprint` and `lastValidatedDestinationFingerprint` (as well as verifying against `mapping.sourceObjectKey` / `mapping.destinationObjectKey`) preserves pipeline identity across schema refreshes while enabling `SyncPlanner` and pipeline validation to detect missing objects or schema drift accurately. *(The API response may optionally enrich object metadata such as current `objectType` or `objectId` when resolving schemas for UI convenience, without storing brittle FK references.)*

---

## 3. Supported Sync Modes

### 3.1 `Full Sync` (`syncMode = "full"`)
- **Behavior:** Reads all records from the resolved `sourceObjectKey` in deterministic bounded batches (`batchSize`, default `500`, max `5_000`) ordered by primary key or stable natural/cursor sort when supported by the source connector.
- **Repeated Execution & Duplicate Avoidance:**
  - `full` + **`upsert`** (Recommended default for SQL/Mongo destinations): Re-running updates existing records matching `conflictKeyFields` and inserts new ones, remaining **idempotent** without creating duplicate destination rows. (Deletes at the source are **not** automatically propagated to the destination unless a future soft-delete or full-replace feature is explicitly introduced.)
  - `full` + **`insert_only`**: Repeated execution inserts again unless a destination unique constraint blocks duplicates (behavior governed by `conflictBehavior`: `'fail'` halts on duplicate violation; `'skip'` ignores conflicts if supported). Pipeline validation **must emit an explicit warning** when pairing `full` sync with `insert_only` without uniqueness enforcement.
- **Bounds & Connectors:** Transient uploaded files (`CSV`/`JSON`) cannot be extracted during scheduled/automated execution because raw file bytes are never persisted by Task 05; only queryable remote sources (SQL, MongoDB, or explicit REST `GET` resource endpoints in Stage 5 runtime) support non-interactive execution.

### 3.2 `Incremental Sync` (`syncMode = "incremental"`)
- **Contract (`IncrementalSyncConfig`):**
  - `cursorFieldPath: str` — Must exist on `sourceObjectKey` with an orderable canonical type: `datetime`, `date`, `integer`, or `number` (monotonic scalar keys). String timestamps are disallowed unless explicitly typed `datetime`/`date` in discovery.
  - `cursorStrategy: 'timestamp' | 'monotonic_id'` — Explicit semantic classification rather than guessing from column names.
  - `lookbackWindowSeconds: int = 0` — Optional overlap (`0..86400`) subtracted from timestamp checkpoints to handle clock skew and in-flight source commits cleanly.
  - `initialCursorValue: ScalarJsonValue | None = None` — Optional lower bound for the initial run; `None` starts from all existing source records and captures the high-water mark cleanly.
  - **Pairing Constraint:** Because lookback overlap and crash-recovery replays can re-read boundary records (`>= lastCommittedCursor - lookback` or `tiebreaker` duplicates), incremental sync with `lookbackWindowSeconds > 0` **requires** an idempotent destination `writeStrategy` (`upsert`, or `insert_only` strictly rejected/warned if `conflictBehavior != 'skip'`).
- **Checkpoint & Failure Recovery Contract:**
  - Checkpoints (`sync_checkpoints`) persist `(pipeline_id, source_object_key)` -> `cursor_field_path`, `cursor_strategy`, `last_committed_cursor` (serialized boundary scalar + optional tiebreaker primary key, **never** arbitrary row payloads or PII), `last_run_id`, and `updated_at`.
  - Extract batches are sorted deterministically (`ORDER BY cursor_col ASC, pk ASC`) with an upper cutoff (`<= snapshot_high_water` or bounded batch limit).
  - **At-Least-Once Checkpoint Ordering:** Each batch writes to the destination first; **only after destination commit succeeds** does `SyncCheckpointRepository` advance `last_committed_cursor` for that batch inside a short metadata transaction. If extraction, transformation, or destination write fails mid-run, the checkpoint remains at the last committed batch so re-running resumes safely without skipping uncommitted records. *(True log-based CDC and streaming remain explicitly out of scope for Stage 5.)*

---

## 4. Destination Write Strategies

| Strategy | Key Requirements | Duplicate Prevention & Idempotency | Partial Failure & Transaction Boundary | Connector Support Assessment | v1 Decision |
| --- | --- | --- | --- | --- | --- |
| **`insert_only`** | None strictly required; optional unique constraint if `conflictBehavior = "skip"`. | Not idempotent on repeated full loads without unique keys (`conflictBehavior: 'fail' \| 'ignore'` / `'skip'`). | Batch-scoped destination transactions (`batchSize`); failed batch rolls back cleanly, leaving prior committed batches intact (`records_failed` counted). | PostgreSQL (`INSERT`), MySQL (`INSERT`), MongoDB (`insertMany`), REST (`POST` single/batch endpoints). | **Support in v1** |
| **`upsert`** | Requires explicit non-empty `conflictKeyFields` (`list[str]`) mapped to destination fields forming a PK/unique index (SQL), `_id`/unique index (Mongo), or declared resource identifier key (REST). | **Idempotent** across retries, full re-runs, and incremental lookback windows cleanly avoiding duplicate rows. | Per-batch transaction on SQL (`INSERT ... ON CONFLICT DO UPDATE` / `ON DUPLICATE KEY UPDATE`), ordered/unordered bulk `updateOne(..., upsert=True)` on MongoDB, or resource `PUT`/`PATCH` on REST when declared. | PostgreSQL, MySQL, MongoDB (all supported); REST API only when endpoint metadata explicitly declares upsert key/method; **not supported** for CSV/JSON static targets or SQL `view`s. | **Support in v1 (Recommended default for DB targets)** |
| **`replace_dataset`** | Destination table/collection ownership (`TRUNCATE`/staging swap or `DELETE ALL`). | Rebuilds target dataset cleanly only if executed atomically in one transaction or shadow-table swap. | High risk on partial failure: MySQL DDL (`TRUNCATE` / `RENAME`) issues implicit commits; REST endpoints lack atomic dataset swap; requires staging permissions. | PostgreSQL (transactional `TRUNCATE` or staging rename), risky on MySQL/Mongo, impossible on generic REST APIs. | **Defer from v1** |

**v1 Write Strategy Decisions:**
1. **Supported in v1 (Steps 02+):** `insert_only` and `upsert`.
2. **Deferred:** `replace_dataset` is blocked at pipeline creation/validation (`UNSUPPORTED_WRITE_STRATEGY`) until a staging-table swap engine and destination capability negotiation exist.
3. **Target Writability Guard:** SQL `view` objects (`objectType == 'view'`) and static `CSV` / `JSON` connections are rejected as write destinations during pipeline validation because they do not provide safe writable table/collection/endpoint targets in Stage 5.

---

## 5. Pipeline & Run Lifecycle State Machines

Configuration health and runtime execution state are modeled **independently** so operators can inspect config readiness (`draft`/`ready`/`invalid`/`disabled`/`archived`) separately from execution run history (`pending`..`completed`).

### 5.1 Pipeline Configuration State Machine (`PipelineConfigStatus`)

```text
  [Create / Edit] ──► draft ──(Validate PASS)──► ready ◄──(Enable + Re-validate PASS)── disabled
                        │                          │  ▲                                     ▲
              (Validate FAIL)           (Drift / Broken / Validate FAIL)                    │
                        ▼                          ▼  │                                     │
                     invalid ◄─────────────────────┘──┴────────────(Disable toggle)─────────┘
                        │
                        └──────────────────────────(Archive)──────────────────────────► archived (immutable)
```

- **`draft`**: Initial state on `POST /api/v1/pipelines` and after any `PUT` changing connections, objects, mapping, sync mode, or write strategy. Never executable directly (`409 PIPELINE_NOT_READY`).
- **`ready`**: Assigned **exclusively** by backend `POST /api/v1/pipelines/{id}/validate` when `isEnabled == true` and all validation checks pass (`errorCount == 0`). Only `ready` pipelines can be triggered to run.
- **`invalid`**: Assigned when `POST /validate` detects errors (e.g., broken mapping, missing required field, missing cursor/conflict key, object dropped on rediscovery, or `invalid` mapping).
- **`disabled`**: Explicit operator pause (`POST /disable` or `isEnabled = false`). Blocks manual or future scheduled runs (`409 PIPELINE_DISABLED`). Re-enabling (`POST /enable`) transitions to **`draft`** (requiring validation cleanly before becoming `ready` — preventing disabled pipelines from executing stale schemas automatically upon re-enable).
- **`archived`**: Soft-retired state (`POST /archive`). Disallows edits and runs; keeps historical `sync_runs` intact for auditability.

### 5.2 Run Execution Lifecycle (`SyncRunStatus`)

```text
  [Trigger] ─► pending ─► queued ─► running ─► completed (terminal)
                 │          │          │  ▲
                 │          │          ▼  │ (retry <= maxRetries)
                 │          │       retrying
                 │          │          │
                 ▼          ▼          ▼
             cancelled   cancelled   failed (terminal)
             (terminal)  (terminal)
```

- **Validated Run States:** `'pending' | 'queued' | 'running' | 'retrying' | 'completed' | 'failed' | 'cancelled'`.
- **Terminal States:** `completed`, `failed`, `cancelled` — immutable once entered (`finishedAt` set).
- **Concurrency & Uniqueness Guarantee:**
  - **Strict single active run per pipeline** in Stage 5 (`WHERE status IN ('pending', 'queued', 'running', 'retrying')` via PostgreSQL partial unique index `uq_sync_runs_active_per_pipeline`).
  - Attempting to start a run while one is active returns **`409 PIPELINE_RUN_ALREADY_ACTIVE`** cleanly.
- **Cancellation Behavior:**
  - `POST /api/v1/sync-runs/{runId}/cancel` sets `cancelRequestedAt = NOW()`.
  - If `pending` or `queued`, transitions immediately to `cancelled`.
  - If `running` or `retrying`, `SyncExecutor` checks cancellation before starting each batch extract/write, stops cleanly without committing uncommitted checkpoints, records accurate partial metrics, and marks `cancelled`.
- **Editing a Pipeline While a Run Is Active:**
  - Allowed on configuration metadata, **never mutating the running execution**: when a `SyncRun` is created, it captures an **immutable execution snapshot** (`pipeline_version`, `mapping_id`, `mapping_version`, `source_schema_fingerprint`, `destination_schema_fingerprint`, resolved mapping rules, sync/write configs) in `sync_runs.execution_snapshot` JSONB. The active run completes cleanly against that snapshot while the edited pipeline enters `draft` (`pipelineVersion + 1`) for subsequent runs. If the operator deletes/disables the pipeline mid-run, active connections are still protected (`ON DELETE RESTRICT` blocks deleting connections/mappings, and cancelling is explicit).

---

## 6. Execution Component Contracts (Design Blueprint for Future Steps)

```text
  API Routes ──► PipelineService ──► SyncPlanner ──► SyncExecutor
                      │                   │               ├──► SourceExtractor (read-only)
                      │                   │               ├──► TransformEngine (preset-only, pure)
                      │                   │               ├──► DestinationWriter (batched writes)
                      ▼                   ▼               ├──► SyncCheckpointRepository (after batch commit)
              PipelineRepository   Mapping/Schema Repos   └──► SyncRunRepository (short metadata tx)
```

1. **`PipelineService`**: Manages pipeline CRUD, enable/disable/archive, optimistic version locking, and orchestrates configuration validation (`POST /validate`). Does **not** execute data movement or decrypt connector secrets.
2. **`SyncPlanner`**: Pure + metadata-reading preflight verifier. Given a `PipelineRecord`, loads current connections, latest source/destination schemas, `MappingRecord`, and checkpoint (if `incremental`), verifies every runtime prerequisite, and produces an immutable, secret-free `CompiledExecutionPlan` **before** any source read or destination write starts.
3. **`SourceExtractor`** *(interface per read-capable connector)*: Opens bounded read-only cursor/stream against source using transiently decrypted credentials (`READ ONLY` SQL transactions, bounded Mongo cursor + `maxTimeMS`, SSRF-safe GET HTTP transport), emitting normalized batch iterators of canonical records (`<= batchSize`, `<= maxBatchBytes`). **Never writes to any destination and never holds DataBridge PostgreSQL pool connections open during external I/O.**
4. **`TransformEngine`**: Pure, deterministic row-mapper applying `MappingRule` definitions (`direct`, `constant`, and registered safe preset lookups for `TransformReference` with scalar `params`). **Must never evaluate user code, expressions, `eval`, SQL strings, or lambdas**, and must reject unregistered presets at planning time cleanly.
5. **`DestinationWriter`** *(interface per write-capable connector)*: Receives transformed batches (`<= batchSize`), applies `insert_only` or `upsert` within per-batch destination transaction boundaries, and returns exact per-batch counts (`written`, `skipped`, `failed`, sanitized non-PII batch error summary). **Never reads or mutates pipeline configuration tables.**
6. **`SyncRunRepository`**: Manages `sync_runs` lifecycle transitions, partial unique active-run locking, status updates, and metric counters in short DataBridge DB transactions.
7. **`SyncCheckpointRepository`**: Reads and atomically advances `sync_checkpoints.last_committed_cursor` per committed batch inside short DataBridge DB transactions.
8. **`SyncExecutor`**: Orchestrates preflight planning (`SyncPlanner`), transient credential decryption (dropped immediately on exit), bounded batch loop (`SourceExtractor` -> `TransformEngine` -> `DestinationWriter` -> checkpoint/metric update), cancellation checks between batches, bounded retry backoff for transient failures, and final terminal state persistence. **Zero external connector I/O inside DataBridge PostgreSQL transactions.**

---

## 7. Pipeline Configuration Validation vs Execution-Time Validation

### 7.1 Prerequisites Checked on `POST /api/v1/pipelines/{pipeline_id}/validate`
A pipeline transitions to `status = "ready"` **only** when **all** checks below pass with `errorCount == 0`:
1. **Pipeline Active:** Pipeline `status != "archived"` and `isEnabled == true` (if disabled, validation still reports structural issues but status remains `"disabled"` — cannot become `"ready"` while disabled).
2. **Connections Exist & Usable:** Both `sourceConnectionId` and `destinationConnectionId` exist in `connections` and their stored config + credentials satisfy connector invariants (`auth_configured` valid for auth-requiring connectors).
3. **Connector Capability Compatibility:**
   - Source connector supports runtime extraction (`PostgreSQL`, `MySQL`, `MongoDB`, `REST API`; `CSV`/`JSON` static connections flagged as non-extractable without uploaded file support).
   - Destination connector supports writable target semantics (`PostgreSQL`, `MySQL`, `MongoDB`, or explicitly declared writable `REST API`; `CSV`/`JSON` rejected for DB/API sync targets in v1).
4. **Schemas & Objects Exist:** Latest discovered schemas exist for both connections (`SCHEMA_NOT_DISCOVERED` / error) and both `sourceObjectKey` and `destinationObjectKey` exist (`SOURCE_OBJECT_NOT_FOUND` / `DESTINATION_OBJECT_NOT_FOUND`). Destination SQL `view`s are rejected (`DESTINATION_OBJECT_READ_ONLY`).
5. **Mapping Binding Match:** Referenced `mappingId` exists and matches **exact** `(sourceConnectionId, sourceObjectKey, destinationConnectionId, destinationObjectKey)` of the pipeline (`MAPPING_PIPELINE_MISMATCH`).
6. **Authoritative Mapping Status:** Referenced mapping currently has `mapping.status == "valid"` (`MAPPING_NOT_VALID`).
7. **Live Schema & Fingerprint Freshness:** Both `mapping.sourceSchemaFingerprint` and `mapping.destinationSchemaFingerprint` match the latest discovered `schema_fingerprint`s (unacknowledged schema drift blocks `ready` status via `SCHEMA_DRIFT_DETECTED` error so stale mappings cannot execute silently). Also verifies mapping `validationSummary` re-check or staleness (`mapping.validationSummary.validatedAt`).
8. **Required Destination Fields Covered:** Confirmed via mapping validation + required-field check on current destination fields.
9. **Sync Mode Contract (`incremental`):**
   - `cursorFieldPath` exists in resolved `sourceObjectKey` fields.
   - `cursorField.canonicalType` matches declared `cursorStrategy` (`datetime`/`date` for `'timestamp'`; `integer`/`number` for `'monotonic_id'`), and warns if `cursorField.nullable == true`.
   - `lookbackWindowSeconds > 0` requires idempotent write strategy (`upsert`, or `insert_only` with `conflictBehavior == 'skip'` + unique key).
10. **Destination Write Strategy Contract:**
    - `writeStrategy` is enabled in v1 (`insert_only` or `upsert`; `replace_dataset` blocked with `UNSUPPORTED_WRITE_STRATEGY`).
    - For `upsert`, `conflictKeyFields` is non-empty, every key field exists on destination object and is targeted by a rule in the mapping, and destination metadata confirms key uniqueness (`primaryKey == true` or `uniqueKey == true` on SQL/Mongo `_id`, or explicit key declaration on REST).
    - Emits non-blocking warning if `full` + `insert_only` has no unique guard against duplicate re-runs.

### 7.2 Configuration Validation vs Execution-Time Validation

| Dimension | Configuration Validation (`POST /pipelines/{id}/validate`) | Execution-Time Validation (`SyncPlanner` Preflight) |
| --- | --- | --- |
| **When it runs** | Explicit operator action after saving/editing pipeline or rediscovering schemas. | Immediately before starting every `SyncRun` (manual or future scheduled). |
| **Mutations** | Updates `pipelines.status` (`ready` / `invalid`), `validation_summary`, and validated version/fingerprints. | Creates/transitions `sync_runs` only; never modifies `pipelines` definitions (except freezing `execution_snapshot`). |
| **External I/O** | **Metadata-only** (PostgreSQL repository reads only; no external connector calls). | Performs live source/destination preflight checks (`SELECT 1`/ping/table reachability) after passing all metadata checks. |
| **Drift handling** | Reports `error` if mapping/schema drifted since mapping validation (`invalid` pipeline). | Fails fast (`failed` run with `SCHEMA_DRIFT_DETECTED` preflight error) if schema changed between validation and run start. |

---

## 8. Proposed Database Architecture (Future Migration `0005`)

> *Proposal only — no migration file is created in Step 01.*

### 8.1 Schema Topology: Normalized Core + Bounded JSONB Configs
Keep relational identities, FKs, concurrency locks, statuses, cursors, and queryable scalar metrics in **first-class indexed columns** across three focused tables (`pipelines`, `sync_runs`, `sync_checkpoints`), while storing mode/strategy sub-options, validation summaries, and immutable run snapshots in constrained `jsonb_typeof(...) = 'object'` JSONB columns (matching Task 05's clean normalization boundary in `0002`–`0004`). Separate `sync_run_metrics` or per-row error tables are **unnecessary** in v1 because `sync_runs` is 1:1 with run summary metrics and keeping scalar counters directly on `sync_runs` makes list/dashboard queries fast with zero joins.

### 8.2 Proposed Tables (`0005_create_pipelines_and_sync_runs.sql`)

#### A. `pipelines`
- **PK:** `id UUID PRIMARY KEY`
- **Unique Index:** `uq_pipelines_lower_name ON pipelines (LOWER(name))`
- **Foreign Keys (all `ON DELETE RESTRICT`):**
  - `source_connection_id UUID NOT NULL REFERENCES connections (id) ON DELETE RESTRICT`
  - `destination_connection_id UUID NOT NULL REFERENCES connections (id) ON DELETE RESTRICT`
  - `mapping_id UUID NOT NULL REFERENCES mappings (id) ON DELETE RESTRICT`
- **Columns & Checks:**
  - `name VARCHAR(120) NOT NULL CHECK (char_length(btrim(name)) > 0)`
  - `description TEXT NULL`
  - `source_object_key VARCHAR(512) NOT NULL CHECK (char_length(btrim(source_object_key)) > 0)`
  - `destination_object_key VARCHAR(512) NOT NULL CHECK (char_length(btrim(destination_object_key)) > 0)`
  - `sync_mode VARCHAR(24) NOT NULL CHECK (sync_mode IN ('full', 'incremental'))`
  - `sync_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(sync_config) = 'object')`
  - `write_strategy VARCHAR(32) NOT NULL CHECK (write_strategy IN ('insert_only', 'upsert', 'replace_dataset'))`
  - `write_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(write_config) = 'object')`
  - `status VARCHAR(24) NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'ready', 'invalid', 'disabled', 'archived'))`
  - `is_enabled BOOLEAN NOT NULL DEFAULT TRUE`
  - `pipeline_version INTEGER NOT NULL DEFAULT 1 CHECK (pipeline_version >= 1)`
  - `last_validated_mapping_version INTEGER NULL`
  - `last_validated_source_fingerprint VARCHAR(64) NULL` (SHA-256 regex check)
  - `last_validated_destination_fingerprint VARCHAR(64) NULL` (SHA-256 regex check)
  - `validation_summary JSONB NULL CHECK (validation_summary IS NULL OR jsonb_typeof(validation_summary) = 'object')`
  - `archived_at TIMESTAMPTZ NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
- **Indexes:** `(source_connection_id)`, `(destination_connection_id)`, `(mapping_id)`, `(status)`, `(created_at DESC, id DESC)`.

#### B. `sync_runs`
- **PK:** `id UUID PRIMARY KEY`
- **FK:** `pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE CASCADE` (or `RESTRICT` if archived-only policy; see Section 13 Decision #1)
- **Columns & Checks:**
  - `pipeline_version INTEGER NOT NULL CHECK (pipeline_version >= 1)`
  - `mapping_id UUID NOT NULL`
  - `mapping_version INTEGER NOT NULL CHECK (mapping_version >= 1)`
  - `trigger_type VARCHAR(24) NOT NULL CHECK (trigger_type IN ('manual', 'scheduled', 'retry'))`
  - `status VARCHAR(24) NOT NULL CHECK (status IN ('pending', 'queued', 'running', 'retrying', 'completed', 'failed', 'cancelled'))`
  - `attempt_number INTEGER NOT NULL DEFAULT 1 CHECK (attempt_number >= 1)`
  - `cancel_requested_at TIMESTAMPTZ NULL`
  - `started_at TIMESTAMPTZ NULL`, `finished_at TIMESTAMPTZ NULL`
  - `records_extracted BIGINT NOT NULL DEFAULT 0 CHECK (records_extracted >= 0)`
  - `records_transformed BIGINT NOT NULL DEFAULT 0 CHECK (records_transformed >= 0)`
  - `records_written BIGINT NOT NULL DEFAULT 0 CHECK (records_written >= 0)`
  - `records_skipped BIGINT NOT NULL DEFAULT 0 CHECK (records_skipped >= 0)`
  - `records_failed BIGINT NOT NULL DEFAULT 0 CHECK (records_failed >= 0)`
  - `batches_completed INTEGER NOT NULL DEFAULT 0 CHECK (batches_completed >= 0)`
  - `duration_ms INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0)`
  - `execution_snapshot JSONB NOT NULL CHECK (jsonb_typeof(execution_snapshot) = 'object')`
  - `error_summary JSONB NULL CHECK (error_summary IS NULL OR jsonb_typeof(error_summary) = 'object')` *(sanitized error code + non-PII message + batch offset only)*
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
- **Partial Unique Concurrency Index:**
  - `CREATE UNIQUE INDEX uq_sync_runs_active_per_pipeline ON sync_runs (pipeline_id) WHERE status IN ('pending', 'queued', 'running', 'retrying');`
- **Indexes:** `(pipeline_id, created_at DESC)`, `(status, created_at DESC)`.

#### C. `sync_checkpoints`
- **PK:** `id UUID PRIMARY KEY`
- **FK:** `pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE CASCADE`
- **Unique Index:** `uq_sync_checkpoints_pipeline_object ON sync_checkpoints (pipeline_id, source_object_key)`
- **Columns:** `source_object_key VARCHAR(512) NOT NULL`, `cursor_field_path VARCHAR(512) NOT NULL`, `cursor_strategy VARCHAR(24) NOT NULL`, `last_committed_cursor JSONB NULL`, `last_run_id UUID NULL REFERENCES sync_runs (id) ON DELETE SET NULL`, `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`.

### 8.3 Concurrency, Deletion & Transaction Strategy
- `PipelineRepository.update` & `update_validation_outcome` enforce `SELECT ... FROM pipelines WHERE id = %s FOR UPDATE` + `expectedVersion` (`409 PIPELINE_VERSION_CONFLICT`).
- **Connection/Mapping Protection:** Update `apps/api/src/app/repositories/base.py` `_CONNECTION_IN_USE_CONSTRAINTS` and add `_MAPPING_IN_USE_CONSTRAINTS` (`pipelines_mapping_id_fkey`) so deleting a connection referenced by a pipeline returns `409 CONNECTION_IN_USE`, and deleting a mapping referenced by a pipeline returns `409 MAPPING_IN_USE`.
- **Short Transactions:** Metadata updates and batch metric/checkpoint advances hold pool connections strictly for single metadata round-trips.

---

## 9. API Contract Proposal (`/api/v1`)

All endpoints adhere to Task 04/05 conventions (`extra="forbid"`, `hide_input_in_errors=True`, camelCase JSON, `ApiErrorResponse` errors, zero credential leakage):

| Method & Path | Purpose | Request / Query Contract | Response & Errors |
| --- | --- | --- | --- |
| `POST /api/v1/pipelines` | Create pipeline | `PipelineCreate` (`name`, `description?`, `sourceConnectionId`, `sourceObjectKey`, `destinationConnectionId`, `destinationObjectKey`, `mappingId`, `syncMode`, `syncConfig`, `writeStrategy`, `writeConfig`, `isEnabled?`) | `201 PipelineResponse` (`status="draft"`, `pipelineVersion=1`). `404`/`409 DUPLICATE_PIPELINE`/`422 INVALID_PIPELINE_CONFIG` |
| `GET /api/v1/pipelines` | List/filter pipelines | `?sourceConnectionId=&destinationConnectionId=&mappingId=&status=&isEnabled=&q=&limit=50&offset=0` | `200 PipelineListResponse` (`items`, `total`, `limit`, `offset`) |
| `GET /api/v1/pipelines/{pipelineId}` | Get pipeline details | Path `pipelineId` (`UUID`) | `200 PipelineResponse` or `404 PIPELINE_NOT_FOUND` |
| `PUT /api/v1/pipelines/{pipelineId}` | Update pipeline (partial) | `PipelineUpdate` (optional fields + `expectedVersion?`); preserves omitted fields; resets `status="draft"` (or `"disabled"` if disabled) | `200 PipelineResponse` (`pipelineVersion + 1`), `409 PIPELINE_VERSION_CONFLICT`, `409 ARCHIVED_PIPELINE` |
| `DELETE /api/v1/pipelines/{pipelineId}` | Delete or archive pipeline | Optional `?archive=true` (or dedicated `/archive` endpoint; rejects hard delete if `sync_runs` exist or cascades only when empty — see Section 13) | `204 No Content` / `409 PIPELINE_HAS_ACTIVE_RUN` |
| `POST /api/v1/pipelines/{pipelineId}/validate` | Validate pipeline config | Empty body (evaluates saved pipeline against current connections, schemas, mapping) | `200 PipelineValidationResponse` (`status: 'ready' \| 'invalid' \| 'disabled'`, `validationSummary`), `409 PIPELINE_VERSION_CONFLICT` |
| `POST /api/v1/pipelines/{pipelineId}/enable` | Enable pipeline | Optional `expectedVersion?` | `200 PipelineResponse` (`isEnabled=true`, `status='draft'` requiring re-validation) |
| `POST /api/v1/pipelines/{pipelineId}/disable` | Disable pipeline | Optional `expectedVersion?` | `200 PipelineResponse` (`isEnabled=false`, `status='disabled'`) |
| `POST /api/v1/pipelines/{pipelineId}/runs` *(future execution step)* | Trigger manual run | Optional `{ expectedVersion?, dryRun?: false }` | `202 SyncRunResponse` (`status='pending'\|'queued'`). `409 PIPELINE_NOT_READY`, `409 PIPELINE_DISABLED`, `409 PIPELINE_RUN_ALREADY_ACTIVE` |
| `GET /api/v1/pipelines/{pipelineId}/runs` *(or `GET /api/v1/sync-runs`)* | List execution runs | `?pipelineId=&status=&limit=50&offset=0` | `200 SyncRunListResponse` (ordered `createdAt DESC`) |
| `GET /api/v1/sync-runs/{runId}` | Get run details & metrics | Path `runId` (`UUID`) | `200 SyncRunResponse` (metrics, timestamps, sanitized `errorSummary`, frozen metadata — never credentials or row samples) |
| `POST /api/v1/sync-runs/{runId}/cancel` *(future execution step)* | Request cooperative cancellation | Empty body | `202 SyncRunResponse` (`cancelRequestedAt` set; `409 RUN_ALREADY_TERMINAL`) |

---

## 10. Frontend Product Design & Integration (`apps/web`)

### 10.1 Recommendation: Structured Guided Editor (Matching Mapping Studio Pattern)
Rather than locking users into a rigid linear multi-page modal wizard (which makes post-validation fixes tedious when jumping back between schema drift, rule selection, and write keys), adopt the **List + Structured Guided Editor** architecture already established cleanly in `ConnectionsPage`, `DataExplorerPage`, and `MappingStudioPage`:

- **Routes (`apps/web/src/App.tsx` & `Sidebar.tsx`):**
  - Replace `/sync-jobs`, `/sync-jobs/new`, `/sync-jobs/:jobId` placeholders cleanly with `/pipelines` (or keep `/sync-jobs` sidebar item navigating cleanly to **Pipelines & Runs**):
    - Pipeline List View: search, source/dest/status/enabled filters, status badge (`Draft`, `Ready`, `Invalid`, `Disabled`, `Archived`), `syncMode` + `writeStrategy` tags, latest run badge, pagination, **Run Now** (enabled only when backend status is `ready` & `isEnabled`), **Enable/Disable**, **Edit**, **Delete/Archive**.
    - Structured Pipeline Editor (grouped step cards with live completion status):
      1. **Identity & Topology:** Name, Description; Source Connection & Discovered Object selector; Destination Connection & Discovered Object selector; filtered **Mapping Selector** (listing saved mappings matching the chosen connections/objects, showing backend status `Valid` / `Invalid` / `Draft` plus quick link to open `/mapping-studio?mappingId=...` if invalid or if user wants to create one first!).
      2. **Sync Mode Configuration:** Radio toggle (`Full Sync` vs `Incremental Sync`). Choosing `Incremental` reveals discovered eligible cursor fields (`datetime`, `date`, `integer`, `number`), cursor strategy selector, optional lookback window (`seconds`), and checkpoint status notice.
      3. **Destination Write Strategy:** Radio selector (`Upsert` vs `Insert Only`, clearly marking `Replace Dataset` unavailable in v1). Choosing `Upsert` presents mapped destination `PK`/`Unique` key checkboxes for `conflictKeyFields`.
      4. **Validation & Execution Controls:** **Save Pipeline** (`POST` / partial `PUT` with `expectedVersion`), **Validate Pipeline** (`POST /validate` rendering backend-authoritative `PipelineValidationSummary` errors/warnings cleanly), and **Recent Runs Panel** listing run statuses and metrics once execution steps are built.
- **Proposed Frontend Files (for subsequent implementation steps):**
  - `apps/web/src/types/pipeline.ts`
  - `apps/web/src/services/pipelineService.ts` (matching `mappingService.ts` timeout, `AbortSignal`, sanitization, `PIPELINE_VERSION_CONFLICT`)
  - `apps/web/src/components/pipelines/` (`PipelineListView.tsx`, `PipelineEditorView.tsx`, `PipelineValidationPanel.tsx`, `SyncRunsPanel.tsx`, `DeletePipelineDialog.tsx`, `pipelineHelpers.ts`)
  - `apps/web/src/pages/PipelinesPage.tsx`

---

## 11. Security, Reliability & Operational Constraints

1. **Credential Secrecy & Lifetime:** Only `SyncExecutor` (inside backend execution workers/tasks) requests credential decryption from `CredentialEncryptionService`; `PipelineService`, `PipelineRepository`, `SyncRunRepository`, API responses, and logs never expose passwords, API keys, bearer tokens, Mongo URIs, or encrypted vault fields.
2. **Source Read-Only & Destination Scoped Permissions:** Source extractors must execute read-only (`SET TRANSACTION READ ONLY` for SQL, read-only cursor finds for Mongo, GET only for REST). Destination writers only target the configured `destinationObjectKey` without DDL modifications.
3. **Bounded Memory, Batching & Timeouts:** Enforce configurable bounds on `batchSize` (`min=1`, `default=500`, `max=5_000`), max in-memory batch byte budget, per-batch query/HTTP timeouts, and total run timeout (`maxRunDurationSeconds`), streaming batch-by-batch rather than loading full datasets into Python memory.
4. **Concurrent Execution & Race Protection:**
   - Partial unique index `uq_sync_runs_active_per_pipeline` prevents overlapping runs per pipeline (`409 PIPELINE_RUN_ALREADY_ACTIVE`).
   - Optimistic `pipeline_version` + `FOR UPDATE` prevents stale edits or stale validations (`409 PIPELINE_VERSION_CONFLICT`).
   - Running jobs read from frozen `sync_runs.execution_snapshot`, isolating active runs from concurrent edits.
5. **Cancellation, Retry & Idempotency:** Bounded retry count (`maxRetries`, default `0..3`, transient network/timeout errors only, exponential backoff), cooperative pre-batch cancellation checks, at-least-once checkpoint advances **after** batch commit, and `upsert` key-based idempotency for safe re-runs.
6. **PII-Free Logs & Error Summaries:** Reuse `redact_sensitive_text` and `SensitiveDataFilter`; `sync_runs.error_summary` records error codes, step phase (`plan`, `extract`, `transform`, `write`), and batch index — **never raw source row values, failing field contents, or SQL bind literals**.
7. **Schema Drift & Referential Integrity:**
   - Execution halts before moving data if schemas drifted (`SCHEMA_DRIFT_DETECTED`) or objects vanished.
   - `ON DELETE RESTRICT` on `pipelines.source_connection_id`, `pipelines.destination_connection_id`, and `pipelines.mapping_id` returns `409 CONNECTION_IN_USE` / `409 MAPPING_IN_USE` so active pipelines cannot be silently orphaned.
8. **Current Authentication / Isolation Boundary:** **DataBridge currently has no user login, JWT/session authentication, RBAC, or workspace tenant isolation** (`WorkspaceContext` on the frontend is UI state only). All API endpoints rely on external deployment network/proxy access control until dedicated authentication & multi-tenancy work is implemented.

---

## 12. Stage 5 Explicit Scope Boundaries

Task 06 Step 01 and early pipeline definition steps remain strictly scoped:
- **NOT in Step 01:** No Python/TypeScript code edits, no SQL migration `0005`, no API endpoints, no UI implementation.
- **NOT in Pipeline Definition step (subsequent Task 06 CRUD/validation steps):** No source data extraction, no destination writes, no transform execution runtime, no background workers/schedulers, no checkpoint execution, and no retry loops until the subsequent execution engine phase.

---

## 13. Open Architectural Decisions Requiring Resolution Before Implementation

1. **Pipeline Delete vs. Archive Policy (`sync_runs` Retention):** Should `DELETE /api/v1/pipelines/{id}` allow hard deletion (cascading `sync_runs` & `sync_checkpoints`), or enforce `ON DELETE RESTRICT` -> require **Archive** (`status = 'archived'`) once a pipeline has execution history? *(Recommendation: Hard delete allowed when `0` runs exist; require Archive once runs exist to preserve operational audit logs.)*
2. **In-Process Execution vs. Dedicated Worker Queue (for Sync Execution Phase):** When Step 06+ execution begins, should manual triggers run via bounded background FastAPI `asyncio.Task` supervised inside the API process for single-node local deployment, or require an external PostgreSQL-backed `FOR UPDATE SKIP LOCKED` / Redis worker process? *(Recommendation: Persist `sync_runs` queue rows in PostgreSQL so a dedicated worker or bounded API runner can claim jobs safely via `FOR UPDATE SKIP LOCKED` without adding Redis dependencies prematurely.)*
3. **Writable Connectors in Sync v1:** Confirm which destinations are writable in v1 (`PostgreSQL`, `MySQL`, `MongoDB` only vs. also supporting declared `REST API` `POST`/`PUT` endpoints with strict SSRF checks), and confirm read-only exclusion of `CSV`/`JSON` static connections during scheduled/manual runs without file re-upload.
4. **Non-Breaking Schema Drift Policy During Execution:** Confirm whether `SyncPlanner` should **always halt** if `sourceSchemaFingerprint` / `destinationSchemaFingerprint` changed since last pipeline validation (strict fail-closed, recommended), or permit execution if additive non-breaking changes were explicitly acknowledged via pipeline re-validation.
5. **Failed Pipeline Behavior When Underlying Mapping Is Edited:** When a user edits a mapping (`PUT /api/v1/mappings/{id}` resets `mapping.status = "draft"`), should referencing `ready` pipelines automatically transition to `draft`/`invalid` at validation/execution preflight (checked dynamically via `mapping.status == 'valid'` + `lastValidatedMappingVersion`), or also eagerly transition referencing `pipelines.status` inside the mapping `PUT` transaction? *(Recommendation: Eagerly mark referencing `ready` pipelines as `'draft'` inside `MappingService.update_mapping` OR reject execution cleanly at `SyncPlanner` preflight — eager transition to `'draft'` gives immediate visibility in the Pipeline List UI.)*

---

## 14. Task 06 Implemented Architecture Status (Completed 2026-11-28)

The following components reflect the exact delivered Task 06 implementation:

- **Database Migration & Persistence (`0005_create_pipelines.sql`, `PipelineRepository`):**
  - Forward-only `pipelines` table persisted in PostgreSQL 16 (without `sync_runs` or `sync_checkpoints`, which remain reserved for Task 07 execution).
  - Enforces `ON DELETE RESTRICT` on `source_connection_id`, `destination_connection_id`, and `mapping_id` (`409 CONNECTION_IN_USE` / `409 MAPPING_IN_USE`).
  - Optimistic concurrency (`pipeline_version` + `FOR UPDATE` -> `409 PIPELINE_VERSION_CONFLICT`) on `PUT /api/v1/pipelines/{id}`, `POST /validate`, `POST /enable`, `POST /disable`, `POST /archive`, and `DELETE`.
  - Mapping edits/invalidations eagerly downgrade referencing `ready` pipelines back to `draft` via `PipelineRepository.reset_ready_status_for_mapping`.
- **Connector Capabilities (`ConnectorCapabilityRegistry` + `GET /api/v1/pipelines/capabilities`):**
  - `PostgreSQL`, `MySQL`, and `MongoDB`: schema discovery, extract, write (`insert_only`, `upsert`), `timestamp` + `monotonic_id` cursors, conflict keys; transactional writes `True` for SQL and `False` for MongoDB; SQL `view`s restricted from write destinations.
  - `REST API`: read-capable (`canExtractData=True`, `canWriteData=False`); incremental cursors disabled in v1.
  - `CSV`, `JSON`: discovery-only via transient uploads (`canExtractData=False`, `canWriteData=False`).
  - All connectors explicitly report `executionImplemented=False`.
- **Implemented API Routes (`/api/v1/pipelines`):**
  - `GET /api/v1/pipelines/capabilities`
  - `POST /api/v1/pipelines` (`201`, initializes `draft`, `isEnabled=true`, `pipelineVersion=1`)
  - `GET /api/v1/pipelines` (search `q`, `sourceConnectionId`, `destinationConnectionId`, `mappingId`, `status`, `isEnabled`, `includeArchived`, pagination; archives excluded by default)
  - `GET /api/v1/pipelines/{pipeline_id}` (enriched secret-free `sourceConnection`, `destinationConnection`, `mapping`, and live `driftStatus`)
  - `PUT /api/v1/pipelines/{pipeline_id}` (true partial update preserving omitted fields and `disabled` state; resets active status to `draft`)
  - `POST /api/v1/pipelines/{pipeline_id}/validate` (authoritative metadata-only evaluation -> `ready`, `invalid`, or `disabled`)
  - `POST /api/v1/pipelines/{pipeline_id}/enable` & `/disable` (re-enabling verifies validation succeeds and transitions `disabled -> draft`; `invalid` pipelines return `422 INVALID_PIPELINE_CONFIG`)
  - `POST /api/v1/pipelines/{pipeline_id}/archive` & `DELETE /api/v1/pipelines/{pipeline_id}` (non-destructive archival keeping rows immutable for run-history/FK auditability)
- **Frontend (`PipelinesPage.tsx`, `/pipelines`, `/pipelines/new`, `/pipelines/:pipelineId`, `/pipelines/:pipelineId/edit`):**
  - Integrated into DataBridge `Sidebar` (`Pipelines`) without altering existing `/sync-jobs*`, `/connections`, `/data-explorer`, or `/mapping-studio` routes.
  - Practical operator usage instructions are documented in [`PIPELINES_USAGE.md`](PIPELINES_USAGE.md).
