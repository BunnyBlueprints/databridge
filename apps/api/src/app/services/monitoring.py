"""Run monitoring, metrics aggregation, structured log query, and retention service."""

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import status

from app.repositories.checkpoints import SyncCheckpointRepository
from app.repositories.execution_logs import SyncExecutionLogRepository
from app.repositories.monitoring import MonitoringRepository
from app.repositories.pipelines import PipelineRepository
from app.repositories.sync_runs import SyncRunRepository
from app.schemas.connections import ConnectionApiError
from app.schemas.monitoring import (
    ExecutionLogSeverity,
    GlobalMonitoringMetricsResponse,
    LogRetentionCleanupRequest,
    LogRetentionCleanupResponse,
    PipelineMetricsResponse,
    RunSortField,
    SortOrder,
    SyncExecutionLogListResponse,
    SyncRunDetailResponse,
    SyncRunMetricsResponse,
)
from app.schemas.pipelines import PipelineSyncMode
from app.schemas.sync_runs import (
    SyncCheckpointStateCounts,
    SyncRunListResponse,
    SyncRunStatus,
    SyncRunTriggerType,
)
from app.services.execution.observability import build_execution_timeline, compute_run_metrics
from app.services.execution.service import SyncExecutionService


def _validate_optional_uuid(raw_id: str | None, *, code: str, label: str) -> str | None:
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


def _parse_required_uuid(raw_id: str, *, code: str, message: str) -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code=code,
            message=message,
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


class MonitoringService:
    """Coordinates read-only observability queries, metrics, and log retention."""

    def __init__(
        self,
        *,
        sync_run_repo: SyncRunRepository,
        checkpoint_repo: SyncCheckpointRepository,
        log_repo: SyncExecutionLogRepository,
        monitoring_repo: MonitoringRepository,
        pipeline_repo: PipelineRepository,
        execution_service: SyncExecutionService,
        default_retention_days: int = 30,
        default_cleanup_batch_limit: int = 5000,
    ) -> None:
        self._run_repo = sync_run_repo
        self._checkpoint_repo = checkpoint_repo
        self._log_repo = log_repo
        self._monitoring_repo = monitoring_repo
        self._pipeline_repo = pipeline_repo
        self._execution_service = execution_service
        self._default_retention_days = default_retention_days
        self._default_cleanup_batch_limit = default_cleanup_batch_limit

    async def list_global_runs(
        self,
        *,
        pipeline_id: str | None = None,
        status_filter: SyncRunStatus | None = None,
        connector_type: str | None = None,
        sync_mode: PipelineSyncMode | None = None,
        trigger_type: SyncRunTriggerType | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        sort_by: RunSortField = "created_at",
        sort_order: SortOrder = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> SyncRunListResponse:
        """Return paginated global run history matching filters and sort order."""
        pid = _validate_optional_uuid(
            pipeline_id,
            code="INVALID_PIPELINE_FILTER",
            label="pipelineId",
        )
        if start_at is not None and end_at is not None and start_at > end_at:
            raise ConnectionApiError(
                error_code="INVALID_DATE_RANGE",
                message="startAt must be earlier than or equal to endAt.",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        items, total = await self._monitoring_repo.list_global_runs(
            pipeline_id=pid,
            status_filter=status_filter,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
            start_at=start_at,
            end_at=end_at,
            search_query=search_query,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
        )
        return SyncRunListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_run_metrics(self, run_id: str) -> SyncRunMetricsResponse:
        """Compute accurate per-run timing, volume, performance, and reliability metrics."""
        canonical_id = _parse_required_uuid(
            run_id, code="RUN_NOT_FOUND", message="Sync run not found."
        )
        run = await self._run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        checkpoints = await self._checkpoint_repo.get_all_by_run(canonical_id)
        counts = (
            await self._checkpoint_repo.get_state_counts(canonical_id)
            if checkpoints
            else SyncCheckpointStateCounts()
        )
        reliability = await self._execution_service.get_run_reliability(canonical_id)
        return compute_run_metrics(
            run=run,
            checkpoint_counts=counts,
            replay_safe=reliability.replaySafe,
            checkpoints=checkpoints,
        )

    async def get_run_detail(self, run_id: str) -> SyncRunDetailResponse:
        """Return unified diagnostic details: run, metrics, reliability, and event timeline."""
        canonical_id = _parse_required_uuid(
            run_id, code="RUN_NOT_FOUND", message="Sync run not found."
        )
        run = await self._run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        checkpoints = await self._checkpoint_repo.get_all_by_run(canonical_id)
        counts = (
            await self._checkpoint_repo.get_state_counts(canonical_id)
            if checkpoints
            else SyncCheckpointStateCounts()
        )
        reliability = await self._execution_service.get_run_reliability(canonical_id)
        logs, _ = await self._log_repo.list_by_run(canonical_id, limit=500, offset=0)
        metrics = compute_run_metrics(
            run=run,
            checkpoint_counts=counts,
            replay_safe=reliability.replaySafe,
            checkpoints=checkpoints,
        )
        timeline = build_execution_timeline(run=run, logs=logs, checkpoints=checkpoints)
        return SyncRunDetailResponse(
            run=run,
            metrics=metrics,
            reliability=reliability,
            checkpointCounts=counts,
            timeline=timeline,
        )

    async def list_run_logs(
        self,
        run_id: str,
        *,
        severity: ExecutionLogSeverity | None = None,
        event_code: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> SyncExecutionLogListResponse:
        """List chronological structured execution logs for a run with safe filters."""
        canonical_id = _parse_required_uuid(
            run_id, code="RUN_NOT_FOUND", message="Sync run not found."
        )
        run = await self._run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if start_at is not None and end_at is not None and start_at > end_at:
            raise ConnectionApiError(
                error_code="INVALID_DATE_RANGE",
                message="startAt must be earlier than or equal to endAt.",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        items, total = await self._log_repo.list_by_run(
            canonical_id,
            severity=severity,
            event_code=event_code,
            start_at=start_at,
            end_at=end_at,
            search_query=search_query,
            limit=limit,
            offset=offset,
        )
        return SyncExecutionLogListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_pipeline_metrics(
        self,
        pipeline_id: str,
        *,
        window_hours: int = 168,
    ) -> PipelineMetricsResponse:
        """Compute aggregated monitoring metrics for one saved pipeline."""
        canonical_pid = _parse_required_uuid(
            pipeline_id, code="PIPELINE_NOT_FOUND", message="Pipeline not found."
        )
        pipeline = await self._pipeline_repo.get_by_id(canonical_pid)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        agg = await self._monitoring_repo.get_aggregated_metrics(
            window_hours=window_hours,
            pipeline_id=canonical_pid,
        )
        return PipelineMetricsResponse(
            pipelineId=pipeline.id,
            pipelineName=pipeline.name,
            windowHours=window_hours,
            statusCounts=agg["statusCounts"],
            successRatePercent=agg["successRatePercent"],
            failureRatePercent=agg["failureRatePercent"],
            lastRunAt=agg["lastRunAt"],
            lastSuccessfulRunAt=agg["lastSuccessfulRunAt"],
            avgDurationMs=agg["avgDurationMs"],
            p50DurationMs=agg["p50DurationMs"],
            p95DurationMs=agg["p95DurationMs"],
            totalRowsExtracted=agg["totalRowsExtracted"],
            totalRowsCommitted=agg["totalRowsCommitted"],
            totalRowsFailed=agg["totalRowsFailed"],
            rowsPerSecond=agg["rowsPerSecond"],
            totalRetryAttempts=agg["totalRetryAttempts"],
            totalRecoveries=agg["totalRecoveries"],
            recentTrend=agg["recentTrend"],
        )

    async def get_global_metrics(
        self,
        *,
        window_hours: int = 168,
        pipeline_id: str | None = None,
        connector_type: str | None = None,
        sync_mode: PipelineSyncMode | None = None,
        trigger_type: SyncRunTriggerType | None = None,
    ) -> GlobalMonitoringMetricsResponse:
        """Compute global monitoring metrics across a bounded window and optional filters."""
        pid = _validate_optional_uuid(
            pipeline_id,
            code="INVALID_PIPELINE_FILTER",
            label="pipelineId",
        )
        agg = await self._monitoring_repo.get_aggregated_metrics(
            window_hours=window_hours,
            pipeline_id=pid,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
        )
        return GlobalMonitoringMetricsResponse(
            windowHours=window_hours,
            statusCounts=agg["statusCounts"],
            successRatePercent=agg["successRatePercent"],
            failureRatePercent=agg["failureRatePercent"],
            avgDurationMs=agg["avgDurationMs"],
            p50DurationMs=agg["p50DurationMs"],
            p95DurationMs=agg["p95DurationMs"],
            totalRowsExtracted=agg["totalRowsExtracted"],
            totalRowsCommitted=agg["totalRowsCommitted"],
            totalRowsFailed=agg["totalRowsFailed"],
            rowsPerSecond=agg["rowsPerSecond"],
            totalRetryAttempts=agg["totalRetryAttempts"],
            totalRecoveries=agg["totalRecoveries"],
            scheduledRuns=agg.get("scheduledRuns", 0),
            manualRuns=agg.get("manualRuns", 0),
            avgDispatchDelayMs=agg.get("avgDispatchDelayMs"),
            recentTrend=agg["recentTrend"],
            connectorBreakdown=agg["connectorBreakdown"],
        )

    async def cleanup_expired_logs(
        self,
        payload: LogRetentionCleanupRequest | None = None,
    ) -> LogRetentionCleanupResponse:
        """Execute or preview bounded execution log cleanup, never touching active runs."""
        req = payload or LogRetentionCleanupRequest()
        retention_days = req.retentionDays or self._default_retention_days
        batch_limit = req.batchLimit or self._default_cleanup_batch_limit
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        eligible, deleted, active_protected = await self._log_repo.cleanup_expired_logs(
            cutoff_timestamp=cutoff,
            dry_run=req.dryRun,
            batch_limit=batch_limit,
        )
        return LogRetentionCleanupResponse(
            retentionDays=retention_days,
            cutoffTimestamp=cutoff,
            dryRun=req.dryRun,
            eligibleCount=eligible,
            deletedCount=deleted,
            activeRunsProtected=active_protected,
            batchLimit=batch_limit,
        )
