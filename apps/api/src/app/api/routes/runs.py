"""API routes for manual pipeline execution triggers, run history, and cancellation."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request, status

from app.api.dependencies.auth import get_auth_service, require_permission
from app.core.authz import (
    PERM_RUNS_CANCEL,
    PERM_RUNS_EXECUTE,
    PERM_RUNS_READ,
    PERM_RUNS_RECOVER,
)
from app.schemas.connections import ApiErrorResponse
from app.schemas.sync_runs import (
    CancelRunRequest,
    RecoverRunRequest,
    SyncCheckpointListResponse,
    SyncRunListResponse,
    SyncRunReliabilityResponse,
    SyncRunResponse,
    SyncRunStatus,
    TransformCatalogResponse,
    TriggerRunRequest,
)
from app.services.auth_service import AuthenticatedActor, AuthService
from app.services.execution.service import SyncExecutionService

router = APIRouter(tags=["Sync Runs"])


def get_sync_execution_service(request: Request) -> SyncExecutionService:
    """Resolve SyncExecutionService from FastAPI application state."""
    return request.app.state.sync_execution_service


@router.get(
    "/api/v1/runs/transforms",
    response_model=TransformCatalogResponse,
    summary="List allowlisted executable field transformation presets",
    responses={status.HTTP_200_OK: {"model": TransformCatalogResponse}},
)
async def list_supported_transforms(
    _actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_READ)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
) -> TransformCatalogResponse:
    """Return every deterministic transform preset allowed in execution plans."""
    return service.list_supported_transforms()


@router.post(
    "/api/v1/pipelines/{pipeline_id}/runs",
    response_model=SyncRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Trigger a manual full-load execution run for a ready, enabled pipeline",
    responses={
        status.HTTP_202_ACCEPTED: {"model": SyncRunResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def trigger_pipeline_run(
    pipeline_id: str,
    payload: TriggerRunRequest | None = Body(default=None),  # noqa: B008
    actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_EXECUTE)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> SyncRunResponse:
    """Validate eligibility, snapshot definition, and start manual execution."""
    run = await service.trigger_run(pipeline_id, payload, actor_user_id=actor.user_id_str)
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="pipeline.run_requested",
        target_resource_type="pipeline",
        target_resource_id=str(run.pipelineId),
        outcome="success",
        context={"runId": str(run.id), "syncMode": run.syncMode},
    )
    return run


@router.get(
    "/api/v1/pipelines/{pipeline_id}/runs",
    response_model=SyncRunListResponse,
    summary="List execution runs for a pipeline",
    responses={
        status.HTTP_200_OK: {"model": SyncRunListResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_pipeline_runs(
    pipeline_id: str,
    status_filter: Annotated[SyncRunStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_READ)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
) -> SyncRunListResponse:
    """Return paginated execution runs ordered newest first."""
    return await service.list_runs(
        pipeline_id,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/runs/{run_id}",
    response_model=SyncRunResponse,
    summary="Get execution status, counters, and error info for a sync run",
    responses={
        status.HTTP_200_OK: {"model": SyncRunResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_sync_run(
    run_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_READ)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
) -> SyncRunResponse:
    """Return durable sync run state and counters by UUID."""
    return await service.get_run(run_id)


@router.post(
    "/api/v1/runs/{run_id}/cancel",
    response_model=SyncRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request cooperative cancellation for a pending or running sync run",
    responses={
        status.HTTP_202_ACCEPTED: {"model": SyncRunResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def cancel_sync_run(
    run_id: str,
    payload: CancelRunRequest | None = Body(default=None),  # noqa: B008
    actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_CANCEL)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> SyncRunResponse:
    """Signal cooperative stop for an active sync run."""
    run = await service.cancel_run(
        run_id,
        reason=payload.reason if payload else None,
        actor_user_id=actor.user_id_str,
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="run.cancelled",
        target_resource_type="sync_run",
        target_resource_id=str(run.id),
        outcome="success",
        context={"reason": payload.reason if payload else None},
    )
    return run


@router.get(
    "/api/v1/runs/{run_id}/checkpoints",
    response_model=SyncCheckpointListResponse,
    summary="List durable batch checkpoints recorded for a sync execution run",
    responses={
        status.HTTP_200_OK: {"model": SyncCheckpointListResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_run_checkpoints(
    run_id: str,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_READ)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
) -> SyncCheckpointListResponse:
    """Return persisted secret-free batch checkpoints ordered by sequence number."""
    return await service.list_run_checkpoints(run_id, limit=limit, offset=offset)


@router.get(
    "/api/v1/runs/{run_id}/reliability",
    response_model=SyncRunReliabilityResponse,
    summary="Inspect retry, recovery, idempotency, and intervention state for a sync run",
    responses={
        status.HTTP_200_OK: {"model": SyncRunReliabilityResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_run_reliability(
    run_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_READ)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
) -> SyncRunReliabilityResponse:
    """Return authoritative backend recovery eligibility and checkpoint summary."""
    return await service.get_run_reliability(run_id)


@router.post(
    "/api/v1/runs/{run_id}/recover",
    response_model=SyncRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Trigger backend-validated recovery resume or safe abort on an interrupted run",
    responses={
        status.HTTP_202_ACCEPTED: {"model": SyncRunResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def recover_sync_run(
    run_id: str,
    payload: RecoverRunRequest | None = Body(default=None),  # noqa: B008
    actor: AuthenticatedActor = Depends(require_permission(PERM_RUNS_RECOVER)),  # noqa: B008
    service: SyncExecutionService = Depends(get_sync_execution_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> SyncRunResponse:
    """Resume from safe checkpoints or safely abort an interrupted/intervention run."""
    run = await service.recover_run(
        run_id,
        payload,
        actor_user_id=actor.user_id_str,
        actor_label=actor.user.email,
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="run.recovered",
        target_resource_type="sync_run",
        target_resource_id=str(run.id),
        outcome="success",
        context={
            "action": payload.action if payload else "resume",
            "reason": payload.reason if payload else None,
        },
    )
    return run
