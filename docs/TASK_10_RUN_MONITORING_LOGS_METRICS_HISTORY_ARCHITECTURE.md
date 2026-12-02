# Task 10: Run Monitoring, Structured Execution Logs, Metrics & History Architecture

## 1. Objective & Architectural Positioning

Task 10 extends DataBridge's execution engine (Tasks 07–09) with durable PostgreSQL observability:
- Chronological, secret-sanitized structured execution logs (`sync_execution_logs`)
- Per-run phase timing & batch attempt snapshots on `sync_runs`
- Global filtered/sorted/paginated run history across pipelines
- SQL-level metrics aggregations (per-run, per-pipeline, and global dashboard/monitoring windows)
- Bounded, active-run-safe log retention cleanup
- Unified **Run Monitor** (`/runs` and `/activity-logs`), **Pipeline Monitoring Metrics**, and tabbed **Run Detail** observability UI (`/runs/:runId`).

---

## 2. Database Schema Extensions (Migration `0009_monitoring_logs_metrics.sql`)

### `sync_runs` Observability Columns & Indexes
- Timing snapshot columns (`BIGINT CHECK (... >= 0)` nullable when unmeasured):
  - `extract_duration_ms`, `transform_duration_ms`, `write_duration_ms`, `retry_backoff_duration_ms`, `recovery_duration_ms`
- Batch attempt accounting columns (`INTEGER NOT NULL DEFAULT 0 CHECK (... >= 0)`):
  - `attempted_batches`, `retried_batches`, `replayed_batches`
- Global query indexes:
  - `idx_sync_runs_status_created_at (status, created_at DESC)`
  - `idx_sync_runs_sync_mode_created_at (sync_mode, created_at DESC)`
  - `idx_sync_runs_started_at (started_at DESC)`
  - `idx_sync_runs_snapshot_gin USING GIN (execution_snapshot)`

### `sync_execution_logs` Table
- Columns: `id` (UUID PK), `run_id` (`sync_runs(id) ON DELETE CASCADE`), `pipeline_id` (`pipelines(id) ON DELETE CASCADE`), `sequence_no`, `severity` (`DEBUG | INFO | WARNING | ERROR`), `event_code`, `phase` (`plan | extract | transform | write | checkpoint | retry | recovery | cursor | lifecycle`), `message`, `context` (JSONB), `event_at`, `created_at`.
- Constraints & Indexes:
  - `uq_sync_execution_logs_run_seq UNIQUE (run_id, sequence_no)` ensures deterministic ordering and idempotent replay/retry inserts (`ON CONFLICT DO NOTHING`).
  - `idx_sync_execution_logs_run_event_seq (run_id, event_at ASC, sequence_no ASC)`
  - `idx_sync_execution_logs_run_severity (run_id, severity, event_at ASC)`
  - `idx_sync_execution_logs_event_at (event_at)` for bounded retention scanning.

---

## 3. Execution Engine Instrumentation & Failure Isolation

Implemented in `app/services/execution/observability.py` and `SyncExecutionService` (`app/services/execution/service.py`):
- **Secret & Payload Safety:** `sanitize_log_message` and `sanitize_log_context` strip tracebacks/newlines, redact `known_secrets` / `known_usernames`, replace forbidden context keys (`password`, `token`, `apiKey`, `rawRows`, `connectionUri`, `dsn`, etc.) with `"[REDACTED]"`, cap depth (`<= 3`), cap array length (`<= 10`), and strictly enforce UTF-8 JSON size bounds (`execution_log_max_context_bytes=4096`, `execution_log_max_message_chars=500`). Zero raw row values or credentials ever reach `sync_execution_logs`.
- **Buffered, Failure-Isolated Recorder (`ExecutionEventRecorder`):** Buffers per-run events, flushes every `flush_batch_size` or immediately at milestone boundaries (`RUN_CREATED`, `RUN_STARTED`, `RETRY_SCHEDULED`, `RECOVERY_CLAIMED`, `INTERVENTION_REQUIRED`, `RUN_CANCELLED`, `CURSOR_COMMITTED`, `RUN_COMPLETED`, `RUN_FAILED`), syncs `sequence_no` above persisted DB logs on recovery resume (`init_sequence_from_db`), and catches any logging write error so log persistence never aborts or corrupts sync execution.
- **Timing Honesty (`null` vs `0`):** Unmeasured/not-started timing fields remain `None` (`null` in JSON, `—` in UI) rather than fabricated zeros. Performance rates (`rowsPerSecond`, `batchesPerSecond`, `avgBatchDurationMs`) return `None` when denominator is zero or unavailable.

---

## 4. Read-Only Monitoring APIs & Bounded Retention (`apps/api/src/app/api/routes/monitoring.py`)

- `GET /api/v1/runs`: Filter by `pipelineId`, `status`, `connectorType`, `syncMode`, `startAt`, `endAt`, LIKE-escaped substring `q`, sort by `created_at | started_at | duration_ms` (`asc | desc`), paginate (`limit`, `offset`).
- `GET /api/v1/runs/{runId}/detail`: Integrated `SyncRunDetailResponse` (`run`, `metrics`, `reliability`, `checkpointCounts`, chronological `timeline` derived strictly from persisted logs or legacy persisted timestamps/checkpoints).
- `GET /api/v1/runs/{runId}/logs`: Paginated chronological structured logs filtered by `severity`, `eventCode`, `startAt`, `endAt`, and escaped `q`.
- `GET /api/v1/runs/{runId}/metrics`: Authoritative `SyncRunMetricsResponse` (`timing`, `processing`, `performance`, `reliability`).
- `GET /api/v1/pipelines/{pipelineId}/metrics?windowHours=...`: SQL-level status counts, success/failure rates, P50/P95 durations (`percentile_cont`), row totals, throughput, retries, recoveries, and `date_trunc` trend buckets.
- `GET /api/v1/monitoring/metrics?windowHours=...`: Global aggregated metrics across filters plus connector-pair breakdown (`sourceConnectorType -> destinationConnectorType`).
- `POST /api/v1/monitoring/logs/retention`: `{ retentionDays?, dryRun?, batchLimit? }` (`batchLimit` in `[100, 50000]`). Counts and deletes expired logs in bounded batches using `WITH victims AS (...) DELETE` while explicitly excluding logs belonging to active runs (`status IN ('pending', 'running', 'retrying', 'recovering')`).

---

## 5. Connector Truthfulness & Out-of-Scope Boundaries

- Real-DB live observability is verified end-to-end against PostgreSQL 16 (and MongoDB 8.0 for execution). MySQL, REST API, CSV, and JSON remain blocked for sync execution (`executionImplemented=false`).
- Note: Automated recurring cron/interval scheduling (`phase='schedule'`, `EVENT_SCHEDULE_TRIGGERED`, and `triggerType` filtering) was added cleanly in Task 11 — see [TASK_11_SCHEDULING_BACKGROUND_EXECUTION_ARCHITECTURE.md](TASK_11_SCHEDULING_BACKGROUND_EXECUTION_ARCHITECTURE.md).
- Deferred beyond Tasks 10–11: Distributed queue workers/brokers, DAG workflow chaining, authentication/RBAC, multi-tenant workspaces, external alert channels (Slack/email/webhooks), and `replace_dataset`.
