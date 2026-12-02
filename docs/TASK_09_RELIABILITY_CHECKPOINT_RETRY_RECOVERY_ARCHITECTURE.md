# DataBridge — Task 09: Reliability, Checkpointing, Retry, Recovery & Idempotency Architecture

## 1. Overview

Task 09 extends the Task 06–08 pipeline definition, execution engine, and incremental cursor infrastructure with durable batch-level checkpointing, bounded transient retries, cooperative cancellation during backoff, lease-protected startup and manual recovery, explicit ambiguity handling, and honest connector idempotency guarantees.

DataBridge **does not claim global exactly-once delivery** across heterogeneous external systems. Instead, it provides **at-least-once durable execution with batch-level checkpoint continuation** and **idempotent replay where supported by destination semantics**, failing closed into `intervention_required` whenever an in-flight destination write cannot be proven committed or rolled back and cannot be safely replayed.

---

## 2. Database Schema & Persistence (`0008_reliability_checkpoints.sql`)

### 2.1 `sync_runs` Extensions
- Expanded status check constraint (`ck_sync_runs_status`) to permit:
  `'pending'`, `'running'`, `'retrying'`, `'recovering'`, `'completed'`, `'failed'`, `'cancelled'`, `'intervention_required'`.
- Partial unique index `uq_sync_runs_active_per_pipeline` keeps `status IN ('pending', 'running', 'retrying', 'recovering')` mutually exclusive per pipeline, while completed/failed/cancelled runs remain in history and `intervention_required` runs require explicit operator `resume` or `abort` via recovery endpoints.
- Added reliability, retry, lease, and intervention columns:
  `retry_attempt`, `max_retries`, `next_retry_at`, `last_retry_error_code`, `recovery_claim_id`, `recovery_lease_expires_at`, `recovery_count`, `last_resumed_at`, `resumed_from_checkpoint_seq`, `idempotency_mode`, `intervention_reason`, `intervention_action_at`.
- Added index `ix_sync_runs_recovery_scan` over `(status, recovery_lease_expires_at)` for startup interrupted-run discovery.

### 2.2 `sync_checkpoints` Table
Persistently records bounded batch checkpoints via `SyncCheckpointRepository` (`apps/api/src/app/repositories/checkpoints.py`):
- Identity & uniqueness:
  - `id` (UUID PK)
  - `run_id` (`REFERENCES sync_runs(id) ON DELETE RESTRICT`)
  - `pipeline_id` (`REFERENCES pipelines(id) ON DELETE RESTRICT`)
  - `sequence_no >= 1` with `UNIQUE (run_id, sequence_no)` (`uq_sync_checkpoints_run_seq`)
  - `idempotency_key` (SHA-256 hex digest) with `UNIQUE (run_id, idempotency_key)` (`uq_sync_checkpoints_run_idem`)
  - Duplicate sequence or idempotency key violations translate cleanly via `apps/api/src/app/repositories/base.py` into `DatabaseConflictError(error_code="DUPLICATE_CHECKPOINT")`.
- State & outcome tracking:
  - `checkpoint_state`: `'pending' | 'processing' | 'committed' | 'failed' | 'retry_pending' | 'ambiguous'`
  - `write_outcome`: `'not_started' | 'in_flight' | 'committed' | 'rolled_back' | 'failed' | 'ambiguous'`
  - `source_boundary`: strictly bounded scalar JSON metadata (`boundaryKind`, `rowCount`, `syncMode`, `connectorType`, `keyFields`, `lastKeyValues`, and for incremental runs `cursorFieldPath`, `cursorCanonicalType`, `minCursorValue`, `maxCursorValue`). **Zero raw source row payloads or secrets are ever stored.**
  - `snapshot_fingerprint`: SHA-256 digest binding the checkpoint to immutable run configuration inputs.
  - Row counters: `rows_extracted`, `rows_transformed`, `rows_inserted`, `rows_updated`, `rows_skipped`, `rows_failed`, plus `retry_count`, `error_code`, `error_message`, `recovery_metadata`, `committed_at`.

---

## 3. Execution, Checkpointing & Commit Semantics

### 3.1 Single-Batch Commit Mode (`commitPerBatch=True`, or MongoDB)
For each extracted batch `(seq_no)`:
1. Build bounded `source_boundary` and deterministic `idempotency_key`.
2. Insert checkpoint (`checkpoint_state='processing'`, `write_outcome='in_flight'`) before calling destination `write_batch(rows)` (or `reopen_for_replay` when replaying an interrupted/retryable batch at the same `sequence_no`).
3. Write batch to destination.
4. Immediately mark checkpoint `committed` with exact batch counters (`rowsInserted`, `rowsUpdated`, `rowsSkipped`), and update `sync_runs` progress and lease expiration.

### 3.2 Single-Transaction PostgreSQL Mode (`commitPerBatch=False`)
When a PostgreSQL destination pipeline disables per-batch commits, all batches share one destination DB transaction inside `writer.open_session(...)`:
- Individual batch checkpoints remain `checkpoint_state='processing'` (`write_outcome='in_flight'`) while the transaction is open.
- Only after `writer.open_session(...)` exits cleanly (proving PostgreSQL transaction `COMMIT`) are those pending batch checkpoints marked `committed`.
- If an error occurs inside the open PostgreSQL transaction, the destination transaction rolls back atomically and un-committed checkpoints are marked `failed` / `retry_pending` with `write_outcome='rolled_back'`.

### 3.3 Incremental Cursor Atomicity
- Each committed batch updates the in-memory `observed_max_cursor` only from committed source batches.
- During crash recovery, `assess_run_recovery` reconstructs counters and `committed_max_cursor` strictly from `checkpoint_state == 'committed'` records.
- `pipeline_cursor_states` is updated atomically **only after full run completion**, never per batch mid-run and never when retry, failure, cancellation, or `intervention_required` occurs.

---

## 4. Retry Policy, Failure Classification & Cancellation

- **Configuration:** Configured per pipeline via `syncConfig.maxRetries` (`0–5`, default `0`) and backed by `RetryPolicy` (`apps/api/src/app/services/execution/reliability.py`) using bounded exponential backoff with symmetric jitter (`compute_retry_delay_seconds`).
- **Retryable Transient Errors:** Extract/connection/network timeouts, connection drops, and PostgreSQL SQLSTATE `40P01` (`DEADLOCK_DETECTED`) / `40001` (`SERIALIZATION_FAILURE`) transaction rollbacks transition the checkpoint to `retry_pending` (with `write_outcome` `'not_started'` or `'rolled_back'`) and transition `sync_runs.status` to `'retrying'` with `retry_attempt`, `next_retry_at`, and `last_retry_error_code`.
- **Non-Retryable Errors:** Authentication failures, missing schema objects, mapping/type cast failures (`TYPE_CONVERSION_ERROR`), `DESTINATION_CONFLICT` (`insert_only` with `conflictBehavior="fail"`), and unsupported connectors fail immediately without burning retry attempts.
- **Ambiguous In-Flight Writes:** Socket drops / timeouts while a single-batch destination write is `in_flight` classify as `AMBIGUOUS_WRITE_OUTCOME`: the checkpoint is marked `checkpoint_state='ambiguous'` (`write_outcome='ambiguous'`), and the run enters `status='intervention_required'` instead of blindly retrying non-idempotent writes.
- **Cooperative Cancellation During Backoff:** `sleep_with_cancellation` wakes immediately when `cancel_event` is set via `POST /api/v1/runs/{runId}/cancel`, marks the run `cancelled` cleanly without modifying the committed incremental cursor.

---

## 5. Recovery, Leasing & Idempotency Strategy Matrix

- **Worker Ownership Leases:** Both startup recovery (`recover_interrupted_runs`) and manual recovery (`POST /api/v1/runs/{runId}/recover`) call `SyncRunRepository.claim_run_for_recovery`, setting a unique `recovery_claim_id` UUID and `recovery_lease_expires_at` (`120s`). Progress updates, retries, checkpoints, and finalization enforce `expected_claim_id`, rejecting stale workers with `STALE_RECOVERY_CLAIM` (`409 Conflict`).
- **Startup Interrupted-Run Recovery:**
  - Unclaimed interrupted runs with **zero checkpoints** preserve Task 07 orphan behavior (`status='failed'`, `error.code='PROCESS_INTERRUPTED'`).
  - Any dangling `'processing'` checkpoints are promoted atomically to `'ambiguous'` (`promote_processing_to_ambiguous`).
  - If ambiguous checkpoints exist, the run transitions to `'intervention_required'` so an operator can review diagnostics and either `resume` (when `replaySafe=True`) or `abort`.
  - Clean between-batch interruptions (only `'committed'` / `'retry_pending'` / `'failed'` checkpoints and a valid continuation boundary) automatically resume from `lastKeyValues` using tuple keyset continuation (`>`).

| Destination Connector | Write Strategy & Config | `idempotencyMode` / Strategy | `replaySafe` | Behavior on Ambiguous Replay |
| :--- | :--- | :--- | :--- | :--- |
| PostgreSQL | `upsert` (`conflictKeyFields`) | `pg_upsert_conflict_key` | `True` | Allowed (`POST /recover` `resume` executes `ON CONFLICT DO UPDATE`) |
| PostgreSQL | `insert_only` + `conflictBehavior="skip"` on PK/Unique | `pg_insert_skip_unique` | `True` | Allowed (`ON CONFLICT DO NOTHING` skips already-inserted keys) |
| PostgreSQL | `insert_only` + `conflictBehavior="fail"` | `pg_insert_fail_non_idempotent` | `False` | Blocked with `409 UNSAFE_RECOVERY_REPLAY` |
| MongoDB | `upsert` (`conflictKeyFields`) | `mongo_upsert_conflict_key` | `True` | Allowed (deterministic `ReplaceOne(..., upsert=True)`) |
| MongoDB | `insert_only` + `conflictBehavior="skip"` on PK/Unique | `mongo_insert_skip_unique` | `True` | Allowed (`ordered=False` duplicate ignore) |
| MongoDB | `insert_only` + `conflictBehavior="fail"` | `mongo_insert_fail_non_idempotent` | `False` | Blocked with `409 UNSAFE_RECOVERY_REPLAY` |
| MySQL / REST / CSV / JSON | Any | `unsupported_connector` | `False` | Execution unsupported (`CONNECTOR_EXECUTION_UNSUPPORTED`) |

---

## 6. Reliability API Endpoints (`apps/api/src/app/api/routes/runs.py`)

- `GET /api/v1/runs/{runId}/checkpoints` (`limit`, `offset`) → `SyncCheckpointListResponse`
- `GET /api/v1/runs/{runId}/reliability` → `SyncRunReliabilityResponse` (`idempotencyMode`, `replaySafe`, `canResume`, `canAbort`, `blockingReason`, `activeRecoveryLease`, `resumedFromCheckpointSeq`, `checkpointCounts`, etc.)
- `POST /api/v1/runs/{runId}/recover` (`{"action": "resume" | "abort", "reason": ..., "actor": ..., "waitForCompletion": ...}`) → `202 Accepted` returning updated `SyncRunResponse`, or `409 UNSAFE_RECOVERY_REPLAY` / `409 RECOVERY_NOT_ELIGIBLE` / `409 RECOVERY_ALREADY_IN_PROGRESS`.

---

## 7. Task 10 Observability Integration

Task 10 instruments Task 09 retry (`RETRY_SCHEDULED`, `RETRY_ATTEMPT_STARTED`), recovery (`RECOVERY_CLAIMED`, `RECOVERY_RESUMED`, `RECOVERY_BLOCKED`), and intervention (`INTERVENTION_REQUIRED`, `INTERVENTION_ABORTED`) lifecycle events into `sync_execution_logs` while tracking `retry_backoff_duration_ms`, `recovery_duration_ms`, `retried_batches`, and `replayed_batches`. See [TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md](TASK_10_RUN_MONITORING_LOGS_METRICS_HISTORY_ARCHITECTURE.md).
