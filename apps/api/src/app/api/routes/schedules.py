"""Versioned API routes for pipeline schedules, preview, history, and scheduler health."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request, status

from app.api.dependencies.auth import get_auth_service, require_permission
from app.core.authz import PERM_DIAGNOSTICS_READ, PERM_SCHEDULES_READ, PERM_SCHEDULES_WRITE
from app.schemas.connections import ApiErrorResponse
from app.schemas.schedules import (
    PipelineScheduleListResponse,
    PipelineScheduleResponse,
    PipelineScheduleUpsertRequest,
    ScheduleActionRequest,
    ScheduleDeleteResponse,
    ScheduledExecutionJobListResponse,
    ScheduledJobStatus,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    SchedulerHealthResponse,
    ScheduleType,
)
from app.services.auth_service import AuthenticatedActor, AuthService
from app.services.scheduling import PipelineSchedulerService

router = APIRouter(tags=["Scheduling"])


def get_scheduler_service(request: Request) -> PipelineSchedulerService:
    """Resolve PipelineSchedulerService from FastAPI application state."""
    return request.app.state.scheduler_service


@router.post(
    "/api/v1/schedules/preview",
    response_model=SchedulePreviewResponse,
    summary="Validate interval or cron expression and preview upcoming execution times",
    responses={
        status.HTTP_200_OK: {"model": SchedulePreviewResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
    },
)
async def preview_schedule(
    payload: SchedulePreviewRequest,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> SchedulePreviewResponse:
    """Validate schedule expression/interval + timezone and compute next N occurrences."""
    return service.preview_schedule(payload)


@router.get(
    "/api/v1/schedules",
    response_model=PipelineScheduleListResponse,
    summary="List recurring pipeline schedules with filters and pagination",
    responses={
        status.HTTP_200_OK: {"model": PipelineScheduleListResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_schedules(
    is_enabled: Annotated[bool | None, Query(alias="isEnabled")] = None,
    schedule_type: Annotated[ScheduleType | None, Query(alias="scheduleType")] = None,
    pipeline_id: Annotated[str | None, Query(alias="pipelineId")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_READ)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> PipelineScheduleListResponse:
    """Return global paginated recurring schedules."""
    return await service.list_schedules(
        is_enabled=is_enabled,
        schedule_type=schedule_type,
        pipeline_id=pipeline_id,
        search_query=q,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/scheduler/status",
    response_model=SchedulerHealthResponse,
    summary="Inspect operational health and backlog diagnostics for the background scheduler",
    responses={
        status.HTTP_200_OK: {"model": SchedulerHealthResponse},
    },
)
async def get_scheduler_status(
    _actor: AuthenticatedActor = Depends(require_permission(PERM_DIAGNOSTICS_READ)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> SchedulerHealthResponse:
    """Return bounded operational metrics separating worker state from DB availability."""
    return await service.get_scheduler_health()


@router.get(
    "/api/v1/scheduler/jobs",
    response_model=ScheduledExecutionJobListResponse,
    summary="List global durable scheduled occurrence jobs",
    responses={
        status.HTTP_200_OK: {"model": ScheduledExecutionJobListResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_scheduler_jobs(
    pipeline_id: Annotated[str | None, Query(alias="pipelineId")] = None,
    schedule_id: Annotated[str | None, Query(alias="scheduleId")] = None,
    job_status: Annotated[ScheduledJobStatus | None, Query(alias="jobStatus")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_READ)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> ScheduledExecutionJobListResponse:
    """Return global scheduled jobs filtered by pipeline, schedule, or job status."""
    return await service.list_jobs(
        pipeline_id=pipeline_id,
        schedule_id=schedule_id,
        job_status=job_status,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/api/v1/pipelines/{pipeline_id}/schedule",
    response_model=PipelineScheduleResponse,
    summary="Get the recurring schedule configuration for a pipeline",
    responses={
        status.HTTP_200_OK: {"model": PipelineScheduleResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_pipeline_schedule(
    pipeline_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_READ)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> PipelineScheduleResponse:
    """Fetch a pipeline's recurring schedule definition and latest pointers."""
    return await service.get_pipeline_schedule(pipeline_id)


@router.post(
    "/api/v1/pipelines/{pipeline_id}/schedule",
    response_model=PipelineScheduleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a recurring schedule for a pipeline",
    responses={
        status.HTTP_201_CREATED: {"model": PipelineScheduleResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def create_pipeline_schedule(
    pipeline_id: str,
    payload: PipelineScheduleUpsertRequest,
    actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> PipelineScheduleResponse:
    """Create a validated interval or cron schedule for a pipeline."""
    created = await service.create_pipeline_schedule(
        pipeline_id, payload, actor_user_id=actor.user_id_str
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="schedule.created",
        target_resource_type="schedule",
        target_resource_id=str(created.id),
        outcome="success",
        context={
            "pipelineId": str(created.pipelineId),
            "scheduleType": created.scheduleType,
            "isEnabled": created.isEnabled,
        },
    )
    return created


@router.put(
    "/api/v1/pipelines/{pipeline_id}/schedule",
    response_model=PipelineScheduleResponse,
    summary="Update a pipeline's recurring schedule configuration",
    responses={
        status.HTTP_200_OK: {"model": PipelineScheduleResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def update_pipeline_schedule(
    pipeline_id: str,
    payload: PipelineScheduleUpsertRequest,
    actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> PipelineScheduleResponse:
    """Update schedule parameters cleanly using optimistic version checks."""
    updated = await service.update_pipeline_schedule(
        pipeline_id, payload, actor_user_id=actor.user_id_str
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="schedule.updated",
        target_resource_type="schedule",
        target_resource_id=str(updated.id),
        outcome="success",
        context={
            "pipelineId": str(updated.pipelineId),
            "scheduleType": updated.scheduleType,
            "isEnabled": updated.isEnabled,
        },
    )
    return updated


@router.delete(
    "/api/v1/pipelines/{pipeline_id}/schedule",
    response_model=ScheduleDeleteResponse,
    summary="Delete a pipeline's active schedule while preserving run history",
    responses={
        status.HTTP_200_OK: {"model": ScheduleDeleteResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def delete_pipeline_schedule(
    pipeline_id: str,
    actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> ScheduleDeleteResponse:
    """Remove recurring schedule configuration while retaining historical execution runs."""
    deleted = await service.delete_pipeline_schedule(pipeline_id)
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="schedule.deleted",
        target_resource_type="schedule",
        target_resource_id=str(deleted.scheduleId),
        outcome="success",
        context={"pipelineId": str(deleted.pipelineId)},
    )
    return deleted


@router.post(
    "/api/v1/pipelines/{pipeline_id}/schedule/enable",
    response_model=PipelineScheduleResponse,
    summary="Enable a pipeline's recurring schedule",
    responses={
        status.HTTP_200_OK: {"model": PipelineScheduleResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def enable_pipeline_schedule(
    pipeline_id: str,
    payload: Annotated[ScheduleActionRequest | None, Body()] = None,
    actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> PipelineScheduleResponse:
    """Enable recurring scheduling and compute the next upcoming run timestamp."""
    expected_version = payload.expectedVersion if payload is not None else None
    updated = await service.enable_pipeline_schedule(
        pipeline_id, expected_version=expected_version, actor_user_id=actor.user_id_str
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="schedule.enabled",
        target_resource_type="schedule",
        target_resource_id=str(updated.id),
        outcome="success",
        context={"pipelineId": str(updated.pipelineId)},
    )
    return updated


@router.post(
    "/api/v1/pipelines/{pipeline_id}/schedule/disable",
    response_model=PipelineScheduleResponse,
    summary="Disable a pipeline's recurring schedule",
    responses={
        status.HTTP_200_OK: {"model": PipelineScheduleResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def disable_pipeline_schedule(
    pipeline_id: str,
    payload: Annotated[ScheduleActionRequest | None, Body()] = None,
    actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_WRITE)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> PipelineScheduleResponse:
    """Disable recurring scheduling cleanly without stopping an in-flight sync run."""
    expected_version = payload.expectedVersion if payload is not None else None
    updated = await service.disable_pipeline_schedule(
        pipeline_id, expected_version=expected_version, actor_user_id=actor.user_id_str
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="schedule.disabled",
        target_resource_type="schedule",
        target_resource_id=str(updated.id),
        outcome="success",
        context={"pipelineId": str(updated.pipelineId)},
    )
    return updated


@router.get(
    "/api/v1/pipelines/{pipeline_id}/schedule/history",
    response_model=ScheduledExecutionJobListResponse,
    summary="List scheduled occurrence history for a specific pipeline",
    responses={
        status.HTTP_200_OK: {"model": ScheduledExecutionJobListResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_pipeline_schedule_history(
    pipeline_id: str,
    job_status: Annotated[ScheduledJobStatus | None, Query(alias="jobStatus")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SCHEDULES_READ)),  # noqa: B008
    service: PipelineSchedulerService = Depends(get_scheduler_service),  # noqa: B008
) -> ScheduledExecutionJobListResponse:
    """Return durable scheduled occurrence history (dispatched, skipped, failed, cancelled)."""
    return await service.list_pipeline_schedule_history(
        pipeline_id,
        job_status=job_status,
        limit=limit,
        offset=offset,
    )
