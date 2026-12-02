# Task 11: Durable Pipeline Scheduling & Background Execution Architecture

## 1. Objective & Architectural Positioning

Task 11 introduces persistent, automated pipeline scheduling and durable background execution integrated into DataBridge's PostgreSQL foundation and Tasks 06–10 execution/observability architecture:
- Durable recurring schedule definitions (`pipeline_schedules`) per pipeline
- Transactional occurrence materialization, deduplication, and leased job dispatch (`scheduled_execution_jobs`)
- Bounded background polling loop wired cleanly into FastAPI `lifespan` (`PipelineSchedulerService`) with zero external queue broker (`Redis`/`RabbitMQ`/`Celery`)
- Server-restart recovery and fencing (`reconcile_on_startup`, `STALE_JOB_CLAIM`, `uq_sync_runs_scheduled_job_id`)
- Global concurrency limiting (`scheduler_max_concurrent_executions`), single-pipeline overlap enforcement (`skip_if_running` including `intervention_required`), and DST/misfire safety
- Integrated **Pipeline Schedule Panel**, global **Schedules** workspace (`/schedules`), and Run Monitoring `triggerType` filtering and metrics (`scheduledRuns`, `manualRuns`, `avgDispatchDelayMs`, `SCHEDULE_TRIGGERED` log phase `'schedule'`).

---

## 2. Database Schema Extensions (Migrations `0010` & `0011`)

### `pipeline_schedules` (`0010_scheduling_background_execution.sql`)
- Enforces 1 recurring schedule per pipeline (`uq_pipeline_schedules_pipeline UNIQUE (pipeline_id)`).
- Supports `'interval'` (`interval_value`, `interval_unit` in `'minutes' | 'hours' | 'days'`) and `'cron'` (`cron_expression` validated 5-field standard cron via `croniter`), with explicit IANA `timezone` (`ZoneInfo`), `is_enabled`, `start_at`, `next_run_at`, `last_scheduled_at`, `last_dispatched_at`, `last_job_id`, `last_run_id`, `last_job_status`, `overlap_policy` (`'skip_if_running'`), `misfire_policy` (`'skip_missed' | 'run_once_if_missed'`), `missed_occurrence_count`, `skipped_occurrence_count`, and optimistic concurrency `schedule_version`.

### `scheduled_execution_jobs` (`0010` + `0011_scheduler_lease_hardening.sql`)
- Durable per-occurrence state machine: `'pending' | 'claimed' | 'dispatched' | 'skipped' | 'failed' | 'cancelled'`.
- Guarantees strict at-most-once materialization per `(schedule_id, schedule_version, scheduled_for)` via `uq_sched_jobs_occurrence_key UNIQUE (occurrence_key)` and `(schedule_id, scheduled_for)` (`uq_sched_jobs_sched_occ`). `poll_and_materialize_due_schedules` uses `ON CONFLICT DO NOTHING` so rapid version edits within the same timestamp second never crash materialization.
- Supports leased distributed-safe claiming via `claim_id UUID`, `claimed_by_instance_id UUID NULL` + `ix_sched_jobs_claimed_instance` (migration `0011`), `claim_expires_at TIMESTAMPTZ`, `attempt_count`, sanitized `reason_code`/`reason_message`, and nullable `sync_run_id REFERENCES sync_runs(id) ON DELETE SET NULL`.

### `scheduler_runtime_state` & `sync_runs` / `sync_execution_logs` Extensions (`0010` + `0011`)
- Singleton `scheduler_runtime_state (singleton_id = 1)` tracks `worker_running`, `last_poll_at`, `last_successful_poll_at`, `last_heartbeat_at`, `last_error_code`, `last_error_message`, plus `owner_instance_id UUID NULL` and `lease_expires_at TIMESTAMPTZ NULL` (migration `0011`) for stale-heartbeat worker detection.
- `sync_runs` adds `schedule_id`, `scheduled_job_id` (`uq_sync_runs_scheduled_job_id`), `scheduled_for`, `dispatch_delay_ms`, and constrains `trigger_type IN ('manual', 'scheduled')`.
- `sync_execution_logs.phase` constraint (`ck_sync_execution_logs_phase`) expands cleanly to include `'schedule'`.

---

## 3. Timezone, DST, Cron & Misfire Semantics (`app/services/scheduling/calculator.py`)

- **Shared Engine:** API occurrence previews (`POST /api/v1/schedules/preview`) and runtime scheduling (`compute_initial_next_run`, `evaluate_due_schedule`) invoke the exact same calculation logic. No independent frontend cron calculation exists.
- **Timezone & DST Safety:** IANA timezones are validated strictly via `zoneinfo.ZoneInfo`. Daily intervals preserve local wall-clock time across DST shifts (pushing non-existent spring-forward gap times cleanly forward rather than failing or silently slipping by an hour). Cron expressions use `croniter` in localized `ZoneInfo` time before normalizing back to UTC.
- **Frequency Guard:** Minimum interval spacing (`scheduler_min_interval_seconds`, default `60s`) rejects sub-minute intervals or high-frequency cron schedules cleanly with `422 SCHEDULE_TOO_FREQUENT`.
- **Bounded Misfire Handling:**
  - `skip_missed` (default): skips downtime occurrences outside the grace window and jumps `next_run_at` to the next upcoming slot (`missed_occurrence_count` incremented).
  - `run_once_if_missed`: coalesces extended downtime to at most `scheduler_max_catchup_occurrences` (default `1`, the most recent due slot) with multi-month scan caps so arbitrarily long outages never cause catch-up storms.

---

## 4. Concurrency, Overlap, Fencing & Recovery (`PipelineSchedulerService`, `ScheduleRepository`, `SyncRunRepository`)

1. **Due Materialization:** `poll_and_materialize_due_schedules` selects due enabled rows with `FOR UPDATE OF s SKIP LOCKED`, inserts `scheduled_execution_jobs` with `ON CONFLICT DO NOTHING`, and advances `next_run_at`. Concurrent pollers never duplicate jobs.
2. **Atomic Global Execution Admission Control (`GLOBAL_ADMISSION_LOCK_KEY = 842_011_001`):**
   - `SyncRunRepository.create_pending_run` (manual triggers), `ScheduleRepository.claim_pending_jobs` (scheduler claim), and `ScheduleRepository.atomic_dispatch_run` (scheduled dispatch) all serialize admission on the single PostgreSQL transaction advisory lock `pg_advisory_xact_lock(842011001)`.
   - Inside that transaction lock, total occupied slots equal live active `sync_runs` (`status IN ('pending', 'running', 'retrying', 'recovering')`) **plus** unexpired `claimed` jobs in `scheduled_execution_jobs` (`claim_expires_at IS NULL OR claim_expires_at >= NOW()`), capped against `scheduler_max_concurrent_executions`.
   - Manual runs exceeding the global cap raise `DatabaseConflictError(error_code="GLOBAL_CONCURRENCY_LIMIT_REACHED")` (`409`). Per-pipeline uniqueness (`PIPELINE_RUN_ALREADY_ACTIVE`) remains enforced alongside global capacity.
3. **Leased Job Claims, Instance Ownership & Expiry Fencing:**
   - Each `PipelineSchedulerService` initializes a unique UUID `self._instance_id` (`str(uuid.uuid4())`) and claims jobs with `claimed_by_instance_id` and `claim_expires_at`.
   - `renew_job_claim` enforces matching `claim_id`, non-expired `claim_expires_at >= NOW()`, and matching `claimed_by_instance_id` (when supplied).
   - `complete_job_terminal` and `atomic_dispatch_run` enforce `job_status = 'claimed'`, matching `claim_id`, and unexpired `claim_expires_at >= NOW()`, raising `STALE_JOB_CLAIM` on lease loss or expiry.
   - Clean worker `shutdown()` calls `release_instance_claims(self._instance_id)`, releasing only that instance's unclaimed-to-run `claimed` rows back to `'pending'` without affecting other live instances.
4. **Transactional Dispatch Eligibility Re-Checks & Overlap Enforcement:**
   - Before dispatch, `_process_claimed_job` checks live schedule, pipeline, and active-run/intervention overlap state.
   - Inside `ScheduleRepository.atomic_dispatch_run`, PostgreSQL atomically re-verifies: live `pipeline_schedules` (`is_enabled = TRUE` and matching `expected_schedule_version`, else `SCHEDULE_DISABLED_OR_UPDATED`), live `pipelines` (`status = 'ready'`, `is_enabled = TRUE`, else `ARCHIVED_PIPELINE` / `PIPELINE_NOT_ELIGIBLE`), global concurrency headroom, and per-pipeline overlap (`PIPELINE_RUN_ALREADY_ACTIVE`). Only when all checks succeed in the same transaction does PostgreSQL insert the `sync_runs` row and mark the job `'dispatched'`.
5. **7 Crash Boundary Guarantees & Recovery:**
   - Crash after occurrence materialization (`pending`): picked up after worker recovery/restart with no duplicate job.
   - Crash while `'claimed'` before dispatch: startup `reconcile_on_startup()` uses `force_reclaim_unexpired=False` so live instances' unexpired claims are never stolen; only expired claims (or `sync_run`-matched claims) are reconciled (`resetPending` vs `markedFailed` past `max_dispatch_attempts`).
   - Crash inside `atomic_dispatch_run` TX: full PostgreSQL rollback leaves zero stranded `sync_runs`.
   - Crash after `atomic_dispatch_run` commit before `launch_persisted_run`: `SyncExecutionService.recover_interrupted_runs()` marks uncommitted-checkpoint `'pending'` runs cleanly as `failed` (`PROCESS_INTERRUPTED`), and `SyncExecutionService` failures from `launch_persisted_run` finalize the run (`EXECUTION_LAUNCH_FAILED`) so jobs never hang forever.
   - Mid-run crash after committed batch checkpoint #1: cursor remains unchanged until run completion; idempotent runs resume from checkpoint keyset state (`Task 09`); ambiguous non-idempotent writes escalate to `intervention_required` (`STALE_RECOVERY_CLAIM` fencing intact).
6. **Worker Heartbeat & Health Staleness (`GET /api/v1/scheduler/status`):**
   - Heartbeats persist `owner_instance_id` and `lease_expires_at` (`scheduler_runtime_state`). `get_scheduler_health()` flags unexpected background loop termination (`WORKER_TASK_STOPPED`) and expired heartbeat/lease timestamps (`WORKER_HEARTBEAT_STALE`) so a crashed worker never reports green `workerRunning=true`.

---

## 5. Scheduling, UI Hardening & Observability Contracts (`apps/api/src/app/api/routes/schedules.py`)

- `POST /api/v1/schedules/preview` — Authoritative validation + next `N` (1–20) UTC & local occurrences.
- `GET /api/v1/schedules` — Filtered (`isEnabled`, `scheduleType`, `pipelineId`, `q`) paginated schedule directory.
- `GET /api/v1/scheduler/status` — Separates `workerRunning` from `databaseHealthy` plus backlog counters (`pendingJobCount`, `claimedJobCount`, `activeScheduledExecutionCount`, `missedOccurrenceCount`, `skippedOccurrenceCount`, `nextScheduledExecutionAt`).
- `GET /api/v1/scheduler/jobs` — Global occurrence audit history (`pipelineId`, `scheduleId`, `jobStatus`).
- `GET | POST | PUT | DELETE /api/v1/pipelines/{pipeline_id}/schedule` — Pipeline schedule CRUD with optimistic `expectedVersion` (`409 SCHEDULE_VERSION_CONFLICT`), `409 ARCHIVED_PIPELINE`, `422 CONNECTOR_EXECUTION_UNSUPPORTED` (MySQL/REST/CSV/JSON blocked from enabled scheduling), and history-preserving delete (`sync_runs` retained).
- `POST /api/v1/pipelines/{pipeline_id}/schedule/enable` & `/disable` — Atomic state transitions preserving active runs on disable.
- `GET /api/v1/pipelines/{pipeline_id}/schedule/history` — Per-pipeline occurrence audit trail.
- **Monitoring Integration & UI Polling Hardening:** `GET /api/v1/runs?triggerType=scheduled|manual`, `GET /api/v1/monitoring/metrics` (`scheduledRuns`, `manualRuns`, `avgDispatchDelayMs`), and `SCHEDULE_TRIGGERED` (`phase='schedule'`) execution logs. `RunMonitoringPage`, `SchedulesPage`, `PipelineRunHistoryPanel`, and `PipelineRunDetailView` enforce single-flight request guards (`inFlightRef`), sequence monotonicity (`requestSeqRef`), `AbortController` cleanup, and tab-visibility polling pause/resume (`visibilitychange` / `document.hidden`).

---

## 6. Supported Deployment Topology, Boundaries & Connector Truthfulness

- **Supported Topology:** Multi-worker / multi-instance FastAPI deployment sharing PostgreSQL is safe for concurrent schedule materialization, atomic global execution admission, per-pipeline overlap exclusion, and lease-fenced dispatch/recovery without external message brokers. `scheduler_runtime_state` remains a single-row (`singleton_id = 1`) diagnostic snapshot reflecting the active heartbeat writer rather than multi-node cluster telemetry.
- **Connectors:** Live scheduled full and incremental syncs are verified against **PostgreSQL 16** and **MongoDB 8.0**. **MySQL**, **REST API**, **CSV**, and **JSON** remain blocked for execution (`executionImplemented=false`).
- **Excluded Beyond Task 11:** External brokers (`Redis`/`RabbitMQ`/`Celery`), Kubernetes orchestrators, DAGs/chaining dependencies, webhooks/event triggers, CDC/streaming, auth/RBAC, multi-tenant workspaces, billing, and external alerting integrations.
