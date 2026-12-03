"""Durable PostgreSQL-backed pipeline scheduler and bounded background job dispatcher."""

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import status

from app.core.errors import sanitize_error_message
from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.connections import ConnectionRepository
from app.repositories.pipelines import PipelineRepository
from app.repositories.schedules import ScheduleRepository
from app.repositories.sync_runs import SyncRunRepository
from app.schemas.connections import ConnectionApiError
from app.schemas.pipelines import PipelineResponse
from app.schemas.schedules import (
    PipelineScheduleListResponse,
    PipelineScheduleResponse,
    PipelineScheduleUpsertRequest,
    ScheduleDeleteResponse,
    ScheduledExecutionJobListResponse,
    ScheduledExecutionJobResponse,
    ScheduledJobStatus,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    SchedulerHealthResponse,
    ScheduleType,
    describe_schedule,
)
from app.schemas.sync_runs import SyncRunCounters, SyncRunErrorInfo
from app.services.connector_capabilities import (
    ConnectorCapabilityRegistry,
    get_connector_capability_registry,
)
from app.services.execution.errors import SyncExecutionError
from app.services.execution.service import SyncExecutionService
from app.services.scheduling.calculator import (
    MisfireEvaluation,
    compute_initial_next_run,
    compute_next_occurrences,
    evaluate_due_schedule,
)

logger = logging.getLogger("databridge.api")


def _parse_pipeline_uuid(raw_id: str) -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="PIPELINE_NOT_FOUND",
            message="Pipeline not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


def _parse_optional_uuid(raw_id: str | None, *, code: str, label: str) -> str | None:
    if raw_id is None or not raw_id.strip():
        return None
    try:
        return str(uuid.UUID(raw_id.strip()))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code=code,
            message=f"{label} identifier must be a valid UUID.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc


class PipelineSchedulerService:
    """Manages pipeline schedules, occurrence previews, polling, claims, and background dispatch."""

    def __init__(
        self,
        *,
        schedule_repo: ScheduleRepository,
        pipeline_repo: PipelineRepository,
        connection_repo: ConnectionRepository,
        sync_run_repo: SyncRunRepository,
        execution_service: SyncExecutionService,
        database_manager: Any | None = None,
        capability_registry: ConnectorCapabilityRegistry | None = None,
        scheduler_enabled: bool = True,
        poll_interval_seconds: float = 5.0,
        job_lease_seconds: int = 60,
        lease_renewal_interval_seconds: float = 15.0,
        batch_size: int = 25,
        max_concurrent_executions: int = 4,
        max_dispatch_attempts: int = 3,
        min_interval_seconds: int = 60,
        max_interval_seconds: int = 31_536_000,
        max_catchup_occurrences: int = 1,
        shutdown_timeout_seconds: float = 10.0,
        instance_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._schedule_repo = schedule_repo
        self._pipeline_repo = pipeline_repo
        self._connection_repo = connection_repo
        self._sync_run_repo = sync_run_repo
        self._execution_service = execution_service
        self._db_manager = database_manager
        self._capability_registry = capability_registry or get_connector_capability_registry()

        self._scheduler_enabled = scheduler_enabled
        self._poll_interval_seconds = poll_interval_seconds
        self._job_lease_seconds = job_lease_seconds
        self._lease_renewal_interval_seconds = lease_renewal_interval_seconds
        self._batch_size = batch_size
        self._max_concurrent_executions = max_concurrent_executions
        self._max_dispatch_attempts = max_dispatch_attempts
        self._min_interval_seconds = min_interval_seconds
        self._max_interval_seconds = max_interval_seconds
        self._max_catchup_occurrences = max_catchup_occurrences
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._instance_id = instance_id or str(uuid.uuid4())

        self._worker_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._worker_running = False
        self._last_poll_at: datetime | None = None
        self._last_successful_poll_at: datetime | None = None
        self._last_heartbeat_at: datetime | None = None
        self._last_error_code: str | None = None
        self._last_error_message: str | None = None

    # ------------------------------------------------------------------
    # Schedule Validation, Preview & CRUD API Operations
    # ------------------------------------------------------------------

    def preview_schedule(self, payload: SchedulePreviewRequest) -> SchedulePreviewResponse:
        """Validate schedule inputs and compute upcoming occurrences via unified engine."""
        now_utc = self._clock().astimezone(UTC)
        occurrences = compute_next_occurrences(
            schedule_type=payload.scheduleType,
            interval_value=payload.intervalValue,
            interval_unit=payload.intervalUnit,
            cron_expression=payload.cronExpression,
            timezone_name=payload.timezone,
            start_at=payload.startAt,
            now_utc=now_utc,
            count=payload.count,
            min_interval_seconds=self._min_interval_seconds,
            max_interval_seconds=self._max_interval_seconds,
        )
        return SchedulePreviewResponse(
            valid=True,
            scheduleType=payload.scheduleType,
            timezone=payload.timezone,
            summary=describe_schedule(
                schedule_type=payload.scheduleType,
                interval_value=payload.intervalValue,
                interval_unit=payload.intervalUnit,
                cron_expression=payload.cronExpression,
                timezone_name=payload.timezone,
            ),
            occurrences=occurrences,
        )

    async def get_pipeline_schedule(self, pipeline_id: str) -> PipelineScheduleResponse:
        """Return the active recurring schedule for a pipeline."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        await self._require_pipeline(canonical_pid)
        sched = await self._schedule_repo.get_by_pipeline_id(canonical_pid)
        if sched is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule is configured for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return sched

    async def create_pipeline_schedule(
        self,
        pipeline_id: str,
        payload: PipelineScheduleUpsertRequest,
        *,
        actor_user_id: str | None = None,
    ) -> PipelineScheduleResponse:
        """Create a recurring schedule for a pipeline and persist its initial next_run_at."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._require_pipeline(canonical_pid)
        if pipeline.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot be scheduled.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if payload.isEnabled:
            await self._require_pipeline_schedulable_when_enabled(pipeline)

        now_utc = self._clock().astimezone(UTC)
        next_run_at = (
            compute_initial_next_run(
                schedule_type=payload.scheduleType,
                interval_value=payload.intervalValue,
                interval_unit=payload.intervalUnit,
                cron_expression=payload.cronExpression,
                timezone_name=payload.timezone,
                start_at=payload.startAt,
                now_utc=now_utc,
                min_interval_seconds=self._min_interval_seconds,
                max_interval_seconds=self._max_interval_seconds,
            )
            if payload.isEnabled
            else None
        )
        if not payload.isEnabled:
            # Validate schedule definition even when saved disabled.
            compute_initial_next_run(
                schedule_type=payload.scheduleType,
                interval_value=payload.intervalValue,
                interval_unit=payload.intervalUnit,
                cron_expression=payload.cronExpression,
                timezone_name=payload.timezone,
                start_at=payload.startAt,
                now_utc=now_utc,
                min_interval_seconds=self._min_interval_seconds,
                max_interval_seconds=self._max_interval_seconds,
            )

        return await self._schedule_repo.create_schedule(
            pipeline_id=canonical_pid,
            schedule_type=payload.scheduleType,
            interval_value=payload.intervalValue,
            interval_unit=payload.intervalUnit,
            cron_expression=payload.cronExpression,
            timezone_name=payload.timezone,
            is_enabled=payload.isEnabled,
            start_at=payload.startAt,
            next_run_at=next_run_at,
            overlap_policy=payload.overlapPolicy,
            misfire_policy=payload.misfirePolicy,
            actor_user_id=actor_user_id,
        )

    async def update_pipeline_schedule(
        self,
        pipeline_id: str,
        payload: PipelineScheduleUpsertRequest,
        *,
        actor_user_id: str | None = None,
    ) -> PipelineScheduleResponse:
        """Update an existing pipeline schedule with optimistic concurrency protection."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._require_pipeline(canonical_pid)
        if pipeline.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipeline schedules cannot be modified.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if payload.isEnabled:
            await self._require_pipeline_schedulable_when_enabled(pipeline)

        now_utc = self._clock().astimezone(UTC)
        computed_next = compute_initial_next_run(
            schedule_type=payload.scheduleType,
            interval_value=payload.intervalValue,
            interval_unit=payload.intervalUnit,
            cron_expression=payload.cronExpression,
            timezone_name=payload.timezone,
            start_at=payload.startAt,
            now_utc=now_utc,
            min_interval_seconds=self._min_interval_seconds,
            max_interval_seconds=self._max_interval_seconds,
        )
        updated = await self._schedule_repo.update_schedule(
            canonical_pid,
            schedule_type=payload.scheduleType,
            interval_value=payload.intervalValue,
            interval_unit=payload.intervalUnit,
            cron_expression=payload.cronExpression,
            timezone_name=payload.timezone,
            is_enabled=payload.isEnabled,
            start_at=payload.startAt,
            next_run_at=computed_next if payload.isEnabled else None,
            overlap_policy=payload.overlapPolicy,
            misfire_policy=payload.misfirePolicy,
            expected_version=payload.expectedVersion,
            actor_user_id=actor_user_id,
        )
        if updated is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule exists for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return updated

    async def enable_pipeline_schedule(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
        actor_user_id: str | None = None,
    ) -> PipelineScheduleResponse:
        """Enable a pipeline's schedule and recalculate its next upcoming occurrence."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._require_pipeline(canonical_pid)
        if pipeline.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot have enabled schedules.",
                http_status=status.HTTP_409_CONFLICT,
            )
        await self._require_pipeline_schedulable_when_enabled(pipeline)

        existing = await self._schedule_repo.get_by_pipeline_id(canonical_pid)
        if existing is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule exists for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        now_utc = self._clock().astimezone(UTC)
        next_run_at = compute_initial_next_run(
            schedule_type=existing.scheduleType,
            interval_value=existing.intervalValue,
            interval_unit=existing.intervalUnit,
            cron_expression=existing.cronExpression,
            timezone_name=existing.timezone,
            start_at=existing.startAt,
            now_utc=now_utc,
            min_interval_seconds=self._min_interval_seconds,
            max_interval_seconds=self._max_interval_seconds,
        )
        updated = await self._schedule_repo.set_enabled(
            canonical_pid,
            enabled=True,
            next_run_at=next_run_at,
            expected_version=expected_version,
            actor_user_id=actor_user_id,
        )
        if updated is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule exists for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return updated

    async def disable_pipeline_schedule(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
        actor_user_id: str | None = None,
    ) -> PipelineScheduleResponse:
        """Disable a pipeline schedule and cancel unstarted pending occurrence jobs."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        await self._require_pipeline(canonical_pid)
        updated = await self._schedule_repo.set_enabled(
            canonical_pid,
            enabled=False,
            next_run_at=None,
            expected_version=expected_version,
            actor_user_id=actor_user_id,
        )
        if updated is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule exists for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return updated

    async def delete_pipeline_schedule(self, pipeline_id: str) -> ScheduleDeleteResponse:
        """Delete a pipeline schedule configuration while preserving historical jobs/runs."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        await self._require_pipeline(canonical_pid)
        deleted_id = await self._schedule_repo.delete_schedule(canonical_pid)
        if deleted_id is None:
            raise ConnectionApiError(
                error_code="SCHEDULE_NOT_FOUND",
                message="No recurring schedule exists for this pipeline.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return ScheduleDeleteResponse(
            deleted=True,
            pipelineId=uuid.UUID(canonical_pid),
            scheduleId=deleted_id,
        )

    async def list_pipeline_schedule_history(
        self,
        pipeline_id: str,
        *,
        job_status: ScheduledJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ScheduledExecutionJobListResponse:
        """List historical scheduled occurrences and outcomes for a pipeline."""
        canonical_pid = _parse_pipeline_uuid(pipeline_id)
        await self._require_pipeline(canonical_pid)
        items, total = await self._schedule_repo.list_jobs(
            pipeline_id=canonical_pid,
            job_status=job_status,
            limit=limit,
            offset=offset,
        )
        return ScheduledExecutionJobListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def list_schedules(
        self,
        *,
        is_enabled: bool | None = None,
        schedule_type: ScheduleType | None = None,
        pipeline_id: str | None = None,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> PipelineScheduleListResponse:
        """List global recurring schedules with filters and pagination."""
        pid = _parse_optional_uuid(
            pipeline_id,
            code="INVALID_PIPELINE_FILTER",
            label="pipelineId",
        )
        items, total = await self._schedule_repo.list_schedules(
            is_enabled=is_enabled,
            schedule_type=schedule_type,
            pipeline_id=pid,
            search_query=search_query,
            limit=limit,
            offset=offset,
        )
        return PipelineScheduleListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def list_jobs(
        self,
        *,
        pipeline_id: str | None = None,
        schedule_id: str | None = None,
        job_status: ScheduledJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ScheduledExecutionJobListResponse:
        """List global durable scheduled execution jobs."""
        pid = _parse_optional_uuid(
            pipeline_id,
            code="INVALID_PIPELINE_FILTER",
            label="pipelineId",
        )
        sid = _parse_optional_uuid(
            schedule_id,
            code="INVALID_SCHEDULE_FILTER",
            label="scheduleId",
        )
        items, total = await self._schedule_repo.list_jobs(
            pipeline_id=pid,
            schedule_id=sid,
            job_status=job_status,
            limit=limit,
            offset=offset,
        )
        return ScheduledExecutionJobListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    def _heartbeat_ttl_seconds(self) -> float:
        return max(15.0, float(self._poll_interval_seconds) * 3.0)

    async def get_scheduler_health(self) -> SchedulerHealthResponse:
        """Return bounded scheduler worker diagnostics separated from DB health."""
        now_utc = self._clock().astimezone(UTC)
        ttl_secs = self._heartbeat_ttl_seconds()
        local_task_alive = self._worker_task is None or not self._worker_task.done()
        local_worker_healthy = self._worker_running and local_task_alive

        db_healthy = True
        if self._db_manager is not None and hasattr(self._db_manager, "check_health"):
            db_healthy = bool(await self._db_manager.check_health())

        diag: dict[str, Any] = {}
        if db_healthy:
            try:
                diag = await self._schedule_repo.get_scheduler_diagnostics()
            except Exception as exc:
                db_healthy = False
                self._last_error_code = type(exc).__name__[:64]
                self._last_error_message = sanitize_error_message(
                    str(exc), "Database error querying scheduler diagnostics."
                )

        if not db_healthy:
            return SchedulerHealthResponse(
                schedulerEnabled=self._scheduler_enabled,
                workerRunning=local_worker_healthy,
                databaseHealthy=False,
                pollIntervalSeconds=self._poll_interval_seconds,
                lastPollAt=self._last_poll_at,
                lastSuccessfulPollAt=self._last_successful_poll_at,
                lastHeartbeatAt=self._last_heartbeat_at,
                lastErrorCode=self._last_error_code or "DATABASE_UNAVAILABLE",
                lastErrorMessage=(
                    self._last_error_message
                    or "PostgreSQL database is unavailable for scheduler operations."
                ),
                enabledScheduleCount=0,
                pendingJobCount=0,
                claimedJobCount=0,
                activeScheduledExecutionCount=0,
                missedOccurrenceCount=0,
                skippedOccurrenceCount=0,
                maxConcurrentExecutions=self._max_concurrent_executions,
                nextScheduledExecutionAt=None,
            )

        effective_hb = self._last_heartbeat_at or diag.get("lastHeartbeatAt")
        err_code = self._last_error_code or diag.get("lastErrorCode")
        err_msg = self._last_error_message or diag.get("lastErrorMessage")

        if self._worker_running and not local_task_alive:
            local_worker_healthy = False
            err_code = err_code or "WORKER_TASK_STOPPED"
            err_msg = err_msg or "Scheduler background loop exited unexpectedly."

        # Detect stale/crashed worker via heartbeat/lease expiration cleanly
        if local_worker_healthy:
            if effective_hb is not None and (now_utc - effective_hb).total_seconds() > ttl_secs:
                local_worker_healthy = False
                err_code = "WORKER_HEARTBEAT_STALE"
                err_msg = "Scheduler worker heartbeat exceeded staleness threshold."
        elif diag.get("dbWorkerRunning"):
            lease_exp = diag.get("dbLeaseExpiresAt")
            hb_fresh = (
                effective_hb is not None and (now_utc - effective_hb).total_seconds() <= ttl_secs
            )
            lease_fresh = lease_exp is not None and lease_exp >= now_utc
            if hb_fresh and (lease_exp is None or lease_fresh):
                local_worker_healthy = True
            else:
                local_worker_healthy = False
                err_code = err_code or "WORKER_HEARTBEAT_STALE"
                err_msg = (
                    err_msg or "Scheduler worker heartbeat lease expired; worker may have crashed."
                )

        return SchedulerHealthResponse(
            schedulerEnabled=self._scheduler_enabled,
            workerRunning=local_worker_healthy,
            databaseHealthy=True,
            pollIntervalSeconds=self._poll_interval_seconds,
            lastPollAt=self._last_poll_at or diag.get("lastPollAt"),
            lastSuccessfulPollAt=(
                self._last_successful_poll_at or diag.get("lastSuccessfulPollAt")
            ),
            lastHeartbeatAt=effective_hb,
            lastErrorCode=err_code,
            lastErrorMessage=err_msg,
            enabledScheduleCount=int(diag.get("enabledScheduleCount", 0)),
            pendingJobCount=int(diag.get("pendingJobCount", 0)),
            claimedJobCount=int(diag.get("claimedJobCount", 0)),
            activeScheduledExecutionCount=int(diag.get("activeScheduledExecutionCount", 0)),
            missedOccurrenceCount=int(diag.get("missedOccurrenceCount", 0)),
            skippedOccurrenceCount=int(diag.get("skippedOccurrenceCount", 0)),
            maxConcurrentExecutions=self._max_concurrent_executions,
            nextScheduledExecutionAt=diag.get("nextScheduledExecutionAt"),
        )

    # ------------------------------------------------------------------
    # Background Scheduler Lifecycle, Polling & Atomic Dispatch
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Initialize expired-lease reconciliation and start the background polling loop safely."""
        if not self._scheduler_enabled:
            logger.info("Background pipeline scheduler is disabled via configuration.")
            return
        if self._worker_task is not None and not self._worker_task.done():
            logger.debug("Duplicate scheduler start ignored; worker already active.")
            return

        self._stop_event.clear()
        await self.reconcile_on_startup()
        self._worker_running = True
        self._last_heartbeat_at = self._clock().astimezone(UTC)
        try:
            await self._schedule_repo.upsert_runtime_heartbeat(
                worker_running=True,
                last_poll_at=self._last_poll_at,
                last_successful_poll_at=self._last_successful_poll_at,
                last_error_code=None,
                last_error_message=None,
                instance_id=self._instance_id,
                lease_seconds=self._heartbeat_ttl_seconds(),
            )
        except Exception as exc:
            logger.debug("Initial scheduler heartbeat skipped: %s", type(exc).__name__)
        self._worker_task = asyncio.create_task(
            self._scheduler_loop(),
            name="databridge-pipeline-scheduler",
        )
        logger.info(
            "Background pipeline scheduler started (instance=%s, poll=%.1fs, max_concurrent=%d).",
            self._instance_id,
            self._poll_interval_seconds,
            self._max_concurrent_executions,
        )

    async def reconcile_on_startup(self) -> dict[str, int]:
        """Safely reconcile ONLY expired scheduled job claims without stealing valid leases."""
        try:
            res = await self._schedule_repo.reclaim_expired_claims(
                max_dispatch_attempts=self._max_dispatch_attempts,
                force_reclaim_unexpired=False,
            )
            if any(v > 0 for v in res.values()):
                logger.info("Startup scheduled job reconciliation completed: %s", res)
            return res
        except Exception as exc:
            logger.warning("Startup schedule reconciliation failed cleanly: %s", type(exc).__name__)
            return {"reconciledDispatched": 0, "resetPending": 0, "markedFailed": 0}

    async def shutdown(self) -> None:
        """Stop claiming new occurrences, release instance-owned claims, and flush heartbeat."""
        self._stop_event.set()
        self._worker_running = False
        if self._worker_task is not None:
            try:
                await asyncio.wait_for(
                    self._worker_task,
                    timeout=self._shutdown_timeout_seconds,
                )
            except TimeoutError:
                self._worker_task.cancel()
                await asyncio.gather(self._worker_task, return_exceptions=True)
            finally:
                self._worker_task = None

        try:
            await self._schedule_repo.release_instance_claims(self._instance_id)
        except Exception as exc:
            logger.debug("Scheduler shutdown claim release skipped: %s", type(exc).__name__)

        try:
            await self._schedule_repo.upsert_runtime_heartbeat(
                worker_running=False,
                last_poll_at=self._last_poll_at,
                last_successful_poll_at=self._last_successful_poll_at,
                last_error_code=self._last_error_code,
                last_error_message=self._last_error_message,
                instance_id=self._instance_id,
                lease_seconds=None,
            )
        except Exception as exc:
            logger.debug("Scheduler shutdown heartbeat skipped: %s", type(exc).__name__)
        logger.info("Background pipeline scheduler stopped.")

    async def _scheduler_loop(self) -> None:
        """Sleep-bounded background poll loop preventing busy-wait and unhandled task death."""
        try:
            while not self._stop_event.is_set():
                await self.run_once()
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._poll_interval_seconds,
                    )
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise
        finally:
            self._worker_running = False

    async def run_once(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        """Execute one bounded poll + claim + dispatch cycle (safe for tests & live worker)."""
        async with self._poll_lock:
            if self._stop_event.is_set():
                return {"materialized": 0, "claimed": 0, "dispatched": 0, "skipped": 0}

            tick_now = (now_utc or self._clock()).astimezone(UTC)
            self._last_poll_at = tick_now
            summary = {"materialized": 0, "claimed": 0, "dispatched": 0, "skipped": 0}

            try:
                await self._schedule_repo.reclaim_expired_claims(
                    max_dispatch_attempts=self._max_dispatch_attempts,
                    force_reclaim_unexpired=False,
                )

                grace_seconds = max(60, int(self._poll_interval_seconds * 3))

                def _evaluate(sched: PipelineScheduleResponse) -> MisfireEvaluation:
                    assert sched.nextRunAt is not None
                    return evaluate_due_schedule(
                        schedule_type=sched.scheduleType,
                        interval_value=sched.intervalValue,
                        interval_unit=sched.intervalUnit,
                        cron_expression=sched.cronExpression,
                        timezone_name=sched.timezone,
                        start_at=sched.startAt,
                        due_next_run_at=sched.nextRunAt,
                        misfire_policy=sched.misfirePolicy,
                        now_utc=tick_now,
                        misfire_grace_seconds=grace_seconds,
                        max_catchup_occurrences=self._max_catchup_occurrences,
                    )

                materialized = await self._schedule_repo.poll_and_materialize_due_schedules(
                    now_utc=tick_now,
                    batch_limit=self._batch_size,
                    evaluator=_evaluate,
                )
                summary["materialized"] = len(materialized)

                claimed_batch = await self._schedule_repo.claim_pending_jobs(
                    now_utc=tick_now,
                    limit=self._batch_size,
                    lease_seconds=self._job_lease_seconds,
                    instance_id=self._instance_id,
                    max_concurrent_executions=self._max_concurrent_executions,
                )
                summary["claimed"] = len(claimed_batch)
                for job, claim_id in claimed_batch:
                    if self._stop_event.is_set():
                        break
                    outcome = await self._process_claimed_job(job, claim_id=claim_id)
                    if outcome == "dispatched":
                        summary["dispatched"] += 1
                    elif outcome == "skipped":
                        summary["skipped"] += 1

                done_at = self._clock().astimezone(UTC)
                self._last_successful_poll_at = done_at
                self._last_heartbeat_at = done_at
                self._last_error_code = None
                self._last_error_message = None
                try:
                    await self._schedule_repo.upsert_runtime_heartbeat(
                        worker_running=self._worker_running,
                        last_poll_at=self._last_poll_at,
                        last_successful_poll_at=self._last_successful_poll_at,
                        last_error_code=None,
                        last_error_message=None,
                        instance_id=self._instance_id,
                        lease_seconds=self._heartbeat_ttl_seconds(),
                    )
                    await self._sync_run_repo.heartbeat_worker_instance(
                        self._instance_id,
                        lease_seconds=self._heartbeat_ttl_seconds(),
                    )
                except Exception as hb_exc:
                    logger.debug("Scheduler heartbeat skipped: %s", type(hb_exc).__name__)
                return summary
            except Exception as exc:
                self._last_error_code = getattr(exc, "error_code", None) or type(exc).__name__[:64]
                self._last_error_message = sanitize_error_message(
                    str(exc), "Scheduler polling cycle failed."
                )
                self._last_heartbeat_at = self._clock().astimezone(UTC)
                logger.warning(
                    "Scheduler poll cycle error [%s]: %s",
                    self._last_error_code,
                    self._last_error_message,
                )
                try:
                    await self._schedule_repo.upsert_runtime_heartbeat(
                        worker_running=self._worker_running,
                        last_poll_at=self._last_poll_at,
                        last_successful_poll_at=self._last_successful_poll_at,
                        last_error_code=self._last_error_code,
                        last_error_message=self._last_error_message,
                        instance_id=self._instance_id,
                        lease_seconds=self._heartbeat_ttl_seconds(),
                    )
                except Exception as hb_exc:
                    logger.debug(
                        "Scheduler error heartbeat skipped: %s",
                        type(hb_exc).__name__,
                    )
                return summary

    async def _process_claimed_job(
        self,
        job: ScheduledExecutionJobResponse,
        *,
        claim_id: str,
    ) -> str:
        """Validate pipeline eligibility, guard overlaps, renew lease, and dispatch atomically."""
        job_id = str(job.id)
        schedule_id = str(job.scheduleId) if job.scheduleId is not None else None
        stop_renewal = asyncio.Event()

        async def _renew_loop() -> None:
            while not stop_renewal.is_set():
                try:
                    await asyncio.wait_for(
                        stop_renewal.wait(),
                        timeout=self._lease_renewal_interval_seconds,
                    )
                    return
                except TimeoutError:
                    ok = await self._schedule_repo.renew_job_claim(
                        job_id,
                        claim_id=claim_id,
                        lease_seconds=self._job_lease_seconds,
                        instance_id=self._instance_id,
                    )
                    if not ok:
                        return

        renewal_task = asyncio.create_task(_renew_loop())
        try:
            if schedule_id is None:
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="cancelled",
                    schedule_id=None,
                    reason_code="SCHEDULE_DELETED",
                    reason_message="Schedule was deleted before job dispatch.",
                )
                return "cancelled"

            sched = await self._schedule_repo.get_by_id(schedule_id)
            if sched is None or not sched.isEnabled or sched.scheduleVersion != job.scheduleVersion:
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="cancelled",
                    schedule_id=schedule_id if sched is not None else None,
                    reason_code="SCHEDULE_DISABLED_OR_UPDATED",
                    reason_message="Schedule was disabled or updated before job dispatch.",
                )
                return "cancelled"

            pipeline = await self._pipeline_repo.get_by_id(str(job.pipelineId))
            if pipeline is None:
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="skipped",
                    schedule_id=schedule_id,
                    reason_code="PIPELINE_NOT_FOUND",
                    reason_message="Referenced pipeline no longer exists.",
                    increment_skipped=True,
                )
                return "skipped"

            if pipeline.status == "archived":
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="skipped",
                    schedule_id=schedule_id,
                    reason_code="ARCHIVED_PIPELINE",
                    reason_message=(
                        "Pipeline is archived; skipping occurrence and disabling schedule."
                    ),
                    increment_skipped=True,
                )
                await self._schedule_repo.disable_by_pipeline_id(str(pipeline.id))
                return "skipped"

            if not pipeline.isEnabled or pipeline.status == "disabled":
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="skipped",
                    schedule_id=schedule_id,
                    reason_code="PIPELINE_DISABLED",
                    reason_message="Pipeline is disabled; skipping scheduled occurrence.",
                    increment_skipped=True,
                )
                return "skipped"

            # Check overlap policy before preparing full execution inputs
            blocking = await self._schedule_repo.get_blocking_run_for_pipeline(str(pipeline.id))
            if blocking is not None:
                _blocking_run_id, blocking_status = blocking
                code = (
                    "INTERVENTION_REQUIRED"
                    if blocking_status == "intervention_required"
                    else "PIPELINE_RUN_ALREADY_ACTIVE"
                )
                msg = (
                    "Previous run requires operator intervention; skipping scheduled run under "
                    "skip_if_running overlap policy."
                    if blocking_status == "intervention_required"
                    else f"Pipeline already has an active run (status={blocking_status}); "
                    "skipping scheduled occurrence."
                )
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="skipped",
                    schedule_id=schedule_id,
                    reason_code=code,
                    reason_message=msg,
                    increment_skipped=True,
                )
                return "skipped"

            try:
                prepared = await self._execution_service.validate_pipeline_for_execution(pipeline)
            except (ConnectionApiError, SyncExecutionError) as exc:
                err_code = getattr(exc, "error_code", "PIPELINE_VALIDATION_FAILED")
                err_msg = sanitize_error_message(
                    str(exc), "Pipeline is not eligible for scheduled execution."
                )
                await self._schedule_repo.complete_job_terminal(
                    job_id,
                    claim_id=claim_id,
                    job_status="skipped",
                    schedule_id=schedule_id,
                    reason_code=err_code[:64],
                    reason_message=err_msg,
                    increment_skipped=True,
                )
                return "skipped"

            now_utc = self._clock().astimezone(UTC)
            delay_ms = max(0, int((now_utc - job.scheduledFor).total_seconds() * 1000))
            exec_meta = self._execution_service.build_execution_metadata(pipeline, prepared)
            exec_meta["scheduleId"] = schedule_id
            exec_meta["scheduledJobId"] = job_id
            exec_meta["scheduledFor"] = job.scheduledFor.isoformat()
            exec_meta["dispatchDelayMs"] = delay_ms

            try:
                created_run, _dispatched_job = await self._schedule_repo.atomic_dispatch_run(
                    job_id=job_id,
                    claim_id=claim_id,
                    schedule_id=schedule_id,
                    scheduled_for=job.scheduledFor,
                    dispatch_delay_ms=delay_ms,
                    pipeline_id=str(pipeline.id),
                    pipeline_version=pipeline.pipelineVersion,
                    mapping_id=str(prepared.mapping.id),
                    mapping_version=prepared.mapping.mappingVersion,
                    sync_mode=pipeline.syncMode,
                    write_strategy=pipeline.writeStrategy,
                    source_connection_id=str(pipeline.sourceConnectionId),
                    source_object_key=pipeline.sourceObjectKey,
                    destination_connection_id=str(pipeline.destinationConnectionId),
                    destination_object_key=pipeline.destinationObjectKey,
                    execution_snapshot=prepared.execution_snapshot,
                    execution_metadata=exec_meta,
                    cursor_strategy=(
                        prepared.cursor_window.strategy
                        if prepared.cursor_window is not None
                        else None
                    ),
                    cursor_field_path=(
                        prepared.cursor_window.field_path
                        if prepared.cursor_window is not None
                        else None
                    ),
                    cursor_before=(
                        prepared.cursor_window.prior_committed_cursor_str
                        if prepared.cursor_window is not None
                        else None
                    ),
                    max_retries=pipeline.syncConfig.maxRetries,
                    idempotency_mode=prepared.idempotency.strategy,
                    expected_schedule_version=job.scheduleVersion,
                    max_concurrent_executions=self._max_concurrent_executions,
                    owner_instance_id=self._instance_id,
                )
            except DatabaseConflictError as exc:
                if exc.error_code == "PIPELINE_RUN_ALREADY_ACTIVE":
                    await self._schedule_repo.complete_job_terminal(
                        job_id,
                        claim_id=claim_id,
                        job_status="skipped",
                        schedule_id=schedule_id,
                        reason_code="PIPELINE_RUN_ALREADY_ACTIVE",
                        reason_message=(
                            "Another run started concurrently before scheduled dispatch completed."
                        ),
                        increment_skipped=True,
                    )
                    return "skipped"
                if exc.error_code == "SCHEDULE_DISABLED_OR_UPDATED":
                    await self._schedule_repo.complete_job_terminal(
                        job_id,
                        claim_id=claim_id,
                        job_status="cancelled",
                        schedule_id=schedule_id,
                        reason_code="SCHEDULE_DISABLED_OR_UPDATED",
                        reason_message=(
                            "Schedule was disabled, deleted, or updated before dispatch."
                        ),
                    )
                    return "cancelled"
                if exc.error_code in ("PIPELINE_NOT_ELIGIBLE", "ARCHIVED_PIPELINE"):
                    await self._schedule_repo.complete_job_terminal(
                        job_id,
                        claim_id=claim_id,
                        job_status="skipped",
                        schedule_id=schedule_id,
                        reason_code=exc.error_code,
                        reason_message=(
                            "Pipeline is archived or disabled before scheduled dispatch."
                        ),
                        increment_skipped=True,
                    )
                    if exc.error_code == "ARCHIVED_PIPELINE":
                        await self._schedule_repo.disable_by_pipeline_id(str(pipeline.id))
                    return "skipped"
                if exc.error_code == "GLOBAL_CONCURRENCY_LIMIT_REACHED":
                    await self._schedule_repo.release_job_claim(job_id, claim_id=claim_id)
                    return "deferred"
                raise

            try:
                await self._execution_service.launch_persisted_run(
                    created_run,
                    pipeline,
                    prepared,
                    wait_for_completion=False,
                )
            except Exception as launch_exc:
                safe_msg = sanitize_error_message(
                    str(launch_exc),
                    "Scheduled sync run failed during background launch.",
                )
                try:
                    await self._sync_run_repo.finalize_run(
                        str(created_run.id),
                        status="failed",
                        counters=SyncRunCounters(),
                        duration_ms=0,
                        error=SyncRunErrorInfo(
                            code="EXECUTION_LAUNCH_FAILED",
                            message=safe_msg[:500],
                            phase="lifecycle",
                        ),
                        cursor_after=created_run.cursorBefore,
                        cursor_advanced=False,
                    )
                except Exception:
                    logger.warning(
                        "Failed to finalize crashed launch run_id=%s",
                        created_run.id,
                    )
                return "failed"
            return "dispatched"
        except DatabaseConflictError as exc:
            if exc.error_code == "STALE_JOB_CLAIM":
                logger.warning("Fenced stale job claim aborted: job_id=%s", job_id)
                return "stale"
            raise
        except DatabaseError as exc:
            logger.warning("Database error processing job_id=%s: %s", job_id, type(exc).__name__)
            return "failed"
        finally:
            stop_renewal.set()
            renewal_task.cancel()
            await asyncio.gather(renewal_task, return_exceptions=True)

    # ------------------------------------------------------------------
    # Internal Guards
    # ------------------------------------------------------------------

    async def _require_pipeline(self, pipeline_id: str) -> PipelineResponse:
        pipeline = await self._pipeline_repo.get_by_id(pipeline_id)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return pipeline

    async def _require_pipeline_schedulable_when_enabled(self, pipeline: PipelineResponse) -> None:
        if not pipeline.isEnabled or pipeline.status == "disabled":
            raise ConnectionApiError(
                error_code="PIPELINE_DISABLED",
                message="Enable the pipeline before enabling recurring scheduling.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if pipeline.status != "ready":
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_READY",
                message=(
                    "Pipeline must be validated and in 'ready' status before enabling a schedule."
                ),
                http_status=status.HTTP_409_CONFLICT,
            )

        src_conn = await self._connection_repo.get_by_id(str(pipeline.sourceConnectionId))
        dst_conn = await self._connection_repo.get_by_id(str(pipeline.destinationConnectionId))
        for role, conn in (("Source", src_conn), ("Destination", dst_conn)):
            if conn is None:
                raise ConnectionApiError(
                    error_code="PIPELINE_VALIDATION_FAILED",
                    message=f"{role} connection is missing.",
                    http_status=status.HTTP_409_CONFLICT,
                )
            cap = self._capability_registry.get(conn.connector_type)
            if cap is None or not cap.executionImplemented:
                raise ConnectionApiError(
                    error_code="CONNECTOR_EXECUTION_UNSUPPORTED",
                    message=(
                        f"{role} connector '{conn.connector_type}' is not supported for "
                        "scheduled sync execution in this release."
                    ),
                    http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
            if pipeline.syncMode == "incremental" and not cap.incrementalExecutionImplemented:
                raise ConnectionApiError(
                    error_code="CONNECTOR_EXECUTION_UNSUPPORTED",
                    message=(
                        f"{role} connector '{conn.connector_type}' does not support "
                        "scheduled incremental execution in this release."
                    ),
                    http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
