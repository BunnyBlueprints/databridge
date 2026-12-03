"""API routes for run monitoring, history filters, structured logs, metrics, and retention."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request, status

from app.api.dependencies.auth import get_auth_service, require_permission
from app.core.authz import PERM_MONITORING_READ, PERM_MONITORING_RETENTION
from app.schemas.connection_test import ConnectorType
from app.schemas.connections import ApiErrorResponse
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
from app.schemas.sync_runs import SyncRunListResponse, SyncRunStatus, SyncRunTriggerType
from app.services.auth_service import AuthenticatedActor, AuthService
from app.services.monitoring import MonitoringService

router = APIRouter(tags=["Monitoring"])


def get_monitoring_service(request: Request) -> MonitoringService:
    """Resolve MonitoringService from FastAPI application state."""
    return request.app.state.monitoring_service


@router.get(
    "/api/v1/runs",
    response_model=SyncRunListResponse,
    summary="List global execution runs with filtering, search, sorting, and pagination",
    responses={
        status.HTTP_200_OK: {"model": SyncRunListResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_global_runs(
    pipeline_id: Annotated[str | None, Query(alias="pipelineId")] = None,
    status_filter: Annotated[SyncRunStatus | None, Query(alias="status")] = None,
    connector_type: Annotated[ConnectorType | None, Query(alias="connectorType")] = None,
    sync_mode: Annotated[PipelineSyncMode | None, Query(alias="syncMode")] = None,
    trigger_type: Annotated[SyncRunTriggerType | None, Query(alias="triggerType")] = None,
    start_at: Annotated[datetime | None, Query(alias="startAt")] = None,
    end_at: Annotated[datetime | None, Query(alias="endAt")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    sort_by: Annotated[RunSortField, Query(alias="sortBy")] = "created_at",
    sort_order: Annotated[SortOrder, Query(alias="sortOrder")] = "desc",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> SyncRunListResponse:
    """Return global paginated execution run history across pipelines."""
    return await service.list_global_runs(
        pipeline_id=pipeline_id,
        status_filter=status_filter,
        connector_type=connector_type,
        sync_mode=sync_mode,
        trigger_type=trigger_type,
        start_at=start_at,
        end_at=end_at,
        search_query=q,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/runs/{run_id}/detail",
    response_model=SyncRunDetailResponse,
    summary="Get unified diagnostic details for a sync execution run",
    responses={
        status.HTTP_200_OK: {"model": SyncRunDetailResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_run_detail(
    run_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> SyncRunDetailResponse:
    """Return integrated diagnostic detail for one execution run."""
    return await service.get_run_detail(run_id)


@router.get(
    "/api/v1/runs/{run_id}/logs",
    response_model=SyncExecutionLogListResponse,
    summary="Query paginated chronological execution logs for a sync run",
    responses={
        status.HTTP_200_OK: {"model": SyncExecutionLogListResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_run_logs(
    run_id: str,
    severity: ExecutionLogSeverity | None = None,
    event_code: Annotated[str | None, Query(alias="eventCode", max_length=64)] = None,
    start_at: Annotated[datetime | None, Query(alias="startAt")] = None,
    end_at: Annotated[datetime | None, Query(alias="endAt")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> SyncExecutionLogListResponse:
    """Return filtered, chronologically ordered structured execution logs for a run."""
    return await service.list_run_logs(
        run_id,
        severity=severity,
        event_code=event_code,
        start_at=start_at,
        end_at=end_at,
        search_query=q,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/runs/{run_id}/metrics",
    response_model=SyncRunMetricsResponse,
    summary="Get execution timing, volume, performance, and reliability metrics for a run",
    responses={
        status.HTTP_200_OK: {"model": SyncRunMetricsResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_run_metrics(
    run_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> SyncRunMetricsResponse:
    """Return calculated timing and throughput metrics for one sync run."""
    return await service.get_run_metrics(run_id)


@router.get(
    "/api/v1/pipelines/{pipeline_id}/metrics",
    response_model=PipelineMetricsResponse,
    summary="Get aggregated monitoring and health metrics for a single pipeline",
    responses={
        status.HTTP_200_OK: {"model": PipelineMetricsResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_pipeline_metrics(
    pipeline_id: str,
    window_hours: Annotated[int, Query(alias="windowHours", ge=1, le=2160)] = 168,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> PipelineMetricsResponse:
    """Return status breakdown, rates, duration percentiles, and trends for one pipeline."""
    return await service.get_pipeline_metrics(pipeline_id, window_hours=window_hours)


@router.get(
    "/api/v1/monitoring/metrics",
    response_model=GlobalMonitoringMetricsResponse,
    summary="Get aggregated platform monitoring metrics for a bounded time window",
    responses={
        status.HTTP_200_OK: {"model": GlobalMonitoringMetricsResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_global_monitoring_metrics(
    window_hours: Annotated[int, Query(alias="windowHours", ge=1, le=2160)] = 168,
    pipeline_id: Annotated[str | None, Query(alias="pipelineId")] = None,
    connector_type: Annotated[ConnectorType | None, Query(alias="connectorType")] = None,
    sync_mode: Annotated[PipelineSyncMode | None, Query(alias="syncMode")] = None,
    trigger_type: Annotated[SyncRunTriggerType | None, Query(alias="triggerType")] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_READ)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
) -> GlobalMonitoringMetricsResponse:
    """Return aggregated run metrics across pipelines inside a bounded time window."""
    return await service.get_global_metrics(
        window_hours=window_hours,
        pipeline_id=pipeline_id,
        connector_type=connector_type,
        sync_mode=sync_mode,
        trigger_type=trigger_type,
    )


@router.post(
    "/api/v1/monitoring/logs/retention",
    response_model=LogRetentionCleanupResponse,
    summary="Execute or preview bounded execution log retention cleanup safely",
    responses={
        status.HTTP_200_OK: {"model": LogRetentionCleanupResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def cleanup_execution_logs(
    payload: LogRetentionCleanupRequest | None = Body(default=None),  # noqa: B008
    actor: AuthenticatedActor = Depends(require_permission(PERM_MONITORING_RETENTION)),  # noqa: B008
    service: MonitoringService = Depends(get_monitoring_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> LogRetentionCleanupResponse:
    """Delete bounded batches of expired terminal-run logs without touching active runs."""
    result = await service.cleanup_expired_logs(payload)
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="monitoring.retention_cleanup",
        target_resource_type="execution_logs",
        target_resource_id=None,
        outcome="success",
        context={
            "dryRun": result.dryRun,
            "retentionDays": result.retentionDays,
            "eligibleCount": result.eligibleCount,
            "deletedCount": result.deletedCount,
        },
    )
    return result
