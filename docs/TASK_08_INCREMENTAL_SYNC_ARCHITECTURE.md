# DataBridge — Task 08: Incremental Sync & Persistent Cursor State Architecture

## 1. Objective & Scope
Task 08 extends DataBridge's Stage 5 synchronization engine with persisted **incremental sync execution** across validated cursor strategies (`timestamp` and `monotonic_id`), complementing existing `full` manual execution without breaking Task 04–07 guarantees.

- **Included in Task 08:**
  - PostgreSQL migration `0007_incremental_sync_cursors.sql` creating `pipeline_cursor_states` and adding `sync_mode`, `cursor_strategy`, `cursor_field_path`, `cursor_before`, `cursor_after`, and `cursor_advanced` audit columns on `sync_runs`.
  - Lossless cursor parsing, normalization, ordering, and non-regression math (`apps/api/src/app/services/execution/cursor.py`).
  - Parameterized incremental source extraction (`>=` / `>` + deterministic tie-break ordering `(cursor_field, pk)` / `_id`) for PostgreSQL 16, MongoDB 8.0, and unit-tested SQL builders for MySQL.
  - Pre-execution compatibility, nullable `monotonic_id` rejection, timestamp tie idempotency checks, configuration-fingerprint drift protection (`CURSOR_CONFIGURATION_MISMATCH`), and atomic post-run cursor advancement (`_commit_incremental_completion`).
  - Cursor inspection & explicit operator reset endpoints (`GET /api/v1/pipelines/{pipeline_id}/cursor`, `POST /api/v1/pipelines/{pipeline_id}/cursor/reset`).
  - Pipeline UI extensions (`PipelineCursorPanel`, `ResetCursorDialog`, `RunPipelineDialog`, `PipelineRunHistoryPanel`, `PipelineRunDetailView`, `PipelineEditorView`).

- **Explicitly Deferred Beyond Task 08:**
  - Mid-run batch resume & `sync_checkpoints` (Task 09).
  - Cron/interval scheduling, background queues, automatic retries/backoff, CDC/log-based replication, streaming, `replace_dataset`, arbitrary SQL/transform expressions, and live MySQL/REST/file execution.

---

## 2. Persistence Model (`0007_incremental_sync_cursors.sql`)

### `pipeline_cursor_states`
- `pipeline_id UUID PRIMARY KEY REFERENCES pipelines(id) ON DELETE RESTRICT`
- `cursor_field_path VARCHAR(255) NOT NULL`
- `cursor_strategy VARCHAR(32) NOT NULL CHECK (cursor_strategy IN ('timestamp', 'monotonic_id'))`
- `cursor_canonical_type VARCHAR(32) NOT NULL CHECK (cursor_canonical_type IN ('integer', 'number', 'date', 'datetime'))`
- `last_committed_cursor TEXT NULL` (canonical lossless representation: UTC ISO-8601 for datetime, ISO-8601 YYYY-MM-DD for date, exact base-10 integer string, or finite exact `Decimal` string — never `float`).
- `cursor_config_fingerprint CHAR(64) NOT NULL` (SHA-256 of canonical `sourceObjectKey`, `destinationObjectKey`, `mappingId`, `cursorFieldPath`, `cursorStrategy`, `writeStrategy`, `conflictKeyFields`, `conflictBehavior`).
- `pipeline_version INTEGER NOT NULL`, `state_version INTEGER NOT NULL DEFAULT 1` (optimistic locking).
- `last_run_id UUID NULL REFERENCES sync_runs(id) ON DELETE SET NULL`, `last_committed_at`, `reset_count`, `last_reset_at`, `created_at`, `updated_at`.

### `sync_runs` Extensions
- `sync_mode` expanded to `('full', 'incremental')`.
- Per-run immutable watermark audit fields: `cursor_strategy`, `cursor_field_path`, `cursor_before`, `cursor_after`, `cursor_advanced BOOLEAN NOT NULL DEFAULT FALSE`.

---

## 3. Incremental Semantics, Tie Handling & Failure Safety

1. **Timestamp (`timestamp`) Inclusive Tie Semantics:**
   - Normalized consistently to UTC `datetime` (or `date`).
   - Subsequent runs filter with **`>=`** `(last_committed_cursor - lookbackWindowSeconds)` — **even when `lookbackWindowSeconds == 0`**. This prevents silently skipping records inserted later with the exact same timestamp as `last_committed_cursor`.
   - Deterministic extraction order: SQL `ORDER BY <cursor_col> ASC, <pk_cols...> ASC`; MongoDB sort `[(cursor_field, 1), ("_id", 1)]`.
   - Validation rejects `timestamp` incremental pipelines paired with non-idempotent `insert_only (fail)` (`TIMESTAMP_TIE_REQUIRES_IDEMPOTENT_WRITE` when `lookbackWindowSeconds == 0`; `LOOKBACK_REQUIRES_IDEMPOTENT_WRITE` when `lookbackWindowSeconds > 0`), requiring `upsert` or `insert_only (skip)` on a unique destination key.

2. **Monotonic ID (`monotonic_id`) Strict Progression:**
   - Supports non-nullable `integer` (arbitrary Python `int` precision) and `number` (finite `Decimal` persisted cleanly through `transform_engine` and MongoDB `Decimal128` without IEEE-754 float rounding).
   - Rejects nullable source cursor columns (`NULLABLE_MONOTONIC_CURSOR_UNSUPPORTED`).
   - First run uses `>= initialCursorValue` if configured (or scans all non-NULL rows). Subsequent runs use **`>`** `last_committed_cursor` (never lookback).

3. **Atomic End-of-Run Commit & Failure Preservation:**
   - Observed maximum cursor across rows is tracked monotonically (`observed_max_cursor`), rejecting `NULL` (`NULL_CURSOR_VALUE`) or malformed runtime cursor values (`INVALID_CURSOR_VALUE`).
   - On DB-backed runs, `SyncExecutionService._commit_incremental_completion` commits `pipeline_cursor_states` (`FOR UPDATE` + `state_version` optimistic check + `cursor_config_fingerprint` check) and finalizes `sync_runs (status='completed', cursor_after, cursor_advanced)` inside a **single PostgreSQL transaction** (`self._sync_run_repo.transaction()`).
   - Conflicting concurrent updates raise `STALE_CURSOR_ADVANCEMENT`, aborting cursor advancement and marking the run `failed`.
   - Any run error, destination conflict, transform error, or cooperative cancellation leaves `pipeline_cursor_states.last_committed_cursor` completely untouched (`cursor_advanced = false`, `cursor_after = cursor_before`).
   - Re-reading lookback/tie rows whose cursor is lower than `last_committed_cursor` never regresses the stored watermark.

4. **Config Drift Guard & Explicit Operator Reset:**
   - Editing `sourceObjectKey`, `destinationObjectKey`, `mappingId`, `cursorFieldPath`, `cursorStrategy`, or `writeStrategy`/`writeConfig` changes `cursor_config_fingerprint` without wiping stored cursor history.
   - Until reverted or explicitly reset via `POST /api/v1/pipelines/{id}/cursor/reset`, `cursorConfigMatchesPipeline = false` and execution blocks with `409 CURSOR_CONFIGURATION_MISMATCH`.
   - Resets require matching `expectedVersion` (when provided), forbid active runs (`409 PIPELINE_RUN_ALREADY_ACTIVE`) and archived pipelines (`409 ARCHIVED_PIPELINE`), clear `last_committed_cursor` to `NULL`, update `cursor_config_fingerprint`, increment `reset_count`, and emit structured audit logs.

5. **Full Load Isolation:**
   - `syncMode="full"` pipelines continue extracting all rows without cursor predicates and never read or advance `pipeline_cursor_states`.

---

## 4. Connector Support & Verification Matrix

| Connector | Full Execution (`executionImplemented`) | Incremental Execution (`incrementalExecutionImplemented`) | Verification Status |
| :--- | :---: | :---: | :--- |
| PostgreSQL | `true` | `true` | Live-verified (PostgreSQL 16): `timestamp` (ties + lookback), `monotonic_id` (`int` + `NUMERIC(30,4)`), failure/cancel preservation, `CURSOR_CONFIGURATION_MISMATCH`, reset |
| MongoDB | `true` | `true` | Live-verified (MongoDB 8.0.32): `timestamp` (UTC `datetime` + ties), `monotonic_id`, cross-connector PG <-> MongoDB |
| MySQL | `false` | `false` | Parameterized SQL extraction & upsert builders unit-tested with spy cursor only (no local MySQL server/Docker) — blocked with `422 CONNECTOR_EXECUTION_UNSUPPORTED` |
| REST API / CSV / JSON | `false` | `false` | Schema discovery only (`canExtractData=false`, `canWriteData=false`) |

---

## 5. Verification Commands

```bash
# Backend formatting, lint, and default (non-DB-dependent) test suite
cd apps/api
uv run ruff format --check src tests && uv run ruff check src tests && uv run pytest -v

# Full backend verification against live PostgreSQL 16 & live MongoDB 8.0
export DATABRIDGE_TEST_DATABASE_URL="postgresql://databridge:test_db_pw@127.0.0.1:55432/databridge"
export DATABRIDGE_TEST_MONGO_URI="mongodb://127.0.0.1:27117"
uv run pytest -v

# Frontend lint, unit tests, and production bundle
cd apps/web
npm run lint && npm run test && npm run build
```

## 6. Task 09 & Task 10 Interaction

For interrupted incremental runs, Task 09 reconstructs committed row counters and `committed_max_cursor` strictly from `checkpoint_state == 'committed'` rows in `sync_checkpoints`, resumes extraction from composite `(cursorFieldPath, pk...)` keyset boundaries, and continues committing `pipeline_cursor_states` atomically **only after full run completion**. See [TASK_09_RELIABILITY_CHECKPOINT_RETRY_RECOVERY_ARCHITECTURE.md](TASK_09_RELIABILITY_CHECKPOINT_RETRY_RECOVERY_ARCHITECTURE.md).

Task 10 records `CURSOR_COMMITTED` structured execution logs and surfaces cursor progression cleanly alongside execution timelines and metrics; see [TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md](TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md).
