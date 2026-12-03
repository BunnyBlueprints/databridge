"""Persistent pipeline definition, lifecycle, validation, and capability API routes."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request, status

from app.api.dependencies.auth import get_auth_service, require_permission
from app.core.authz import PERM_CURSORS_RESET, PERM_PIPELINES_READ, PERM_PIPELINES_WRITE
from app.schemas.connections import ApiErrorResponse
from app.schemas.pipelines import (
    ConnectorCapabilityListResponse,
    PipelineActionRequest,
    PipelineCreate,
    PipelineCursorStateResponse,
    PipelineListResponse,
    PipelineResponse,
    PipelineStatus,
    PipelineUpdate,
    PipelineValidationResponse,
    ResetCursorRequest,
)
from app.services.auth_service import AuthenticatedActor, AuthService
from app.services.pipelines import PipelineService

router = APIRouter(prefix="/api/v1/pipelines", tags=["Pipelines"])


def get_pipeline_service(request: Request) -> PipelineService:
    """Resolve PipelineService from FastAPI application state."""
    return request.app.state.pipeline_service


@router.get(
    "/capabilities",
    response_model=ConnectorCapabilityListResponse,
    summary="List connector capabilities supported for DataBridge pipelines",
)
async def get_connector_capabilities(
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_READ)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> ConnectorCapabilityListResponse:
    """Return authoritative connector read, write, incremental, and upsert capabilities."""
    return service.list_capabilities()


@router.post(
    "",
    response_model=PipelineResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new draft synchronization pipeline definition",
    responses={
        status.HTTP_201_CREATED: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def create_pipeline(
    payload: PipelineCreate,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Persist a new draft pipeline linking source, destination, and mapping."""
    return await service.create_pipeline(payload)


@router.get(
    "",
    response_model=PipelineListResponse,
    summary="List persistent synchronization pipelines",
    responses={
        status.HTTP_200_OK: {"model": PipelineListResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def list_pipelines(
    source_connection_id: Annotated[str | None, Query(alias="sourceConnectionId")] = None,
    destination_connection_id: Annotated[str | None, Query(alias="destinationConnectionId")] = None,
    mapping_id: Annotated[str | None, Query(alias="mappingId")] = None,
    status_filter: Annotated[PipelineStatus | None, Query(alias="status")] = None,
    is_enabled: Annotated[bool | None, Query(alias="isEnabled")] = None,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_READ)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineListResponse:
    """List saved pipelines with optional filters, search, and pagination."""
    return await service.list_pipelines(
        source_connection_id=source_connection_id,
        destination_connection_id=destination_connection_id,
        mapping_id=mapping_id,
        status_filter=status_filter,
        is_enabled=is_enabled,
        include_archived=include_archived,
        search_query=q,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{pipeline_id}",
    response_model=PipelineResponse,
    summary="Get one saved pipeline definition with summaries and validation status",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_pipeline(
    pipeline_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_READ)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Return full secret-free configuration and drift/validation status for a pipeline."""
    return await service.get_pipeline(pipeline_id)


@router.put(
    "/{pipeline_id}",
    response_model=PipelineResponse,
    summary="Partially update a saved pipeline definition",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def update_pipeline(
    pipeline_id: str,
    payload: PipelineUpdate,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Update pipeline fields partially with optimistic version locking."""
    return await service.update_pipeline(pipeline_id, payload)


@router.post(
    "/{pipeline_id}/validate",
    response_model=PipelineValidationResponse,
    status_code=status.HTTP_200_OK,
    summary="Validate a pipeline against current schemas, mapping, and capabilities",
    responses={
        status.HTTP_200_OK: {"model": PipelineValidationResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def validate_pipeline(
    pipeline_id: str,
    payload: Annotated[PipelineActionRequest | None, Body()] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineValidationResponse:
    """Evaluate pipeline readiness on the backend and persist outcome atomically."""
    return await service.validate_pipeline(
        pipeline_id,
        expected_version=payload.expectedVersion if payload is not None else None,
    )


@router.post(
    "/{pipeline_id}/enable",
    response_model=PipelineResponse,
    status_code=status.HTTP_200_OK,
    summary="Enable a pipeline after verifying backend validation succeeds",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def enable_pipeline(
    pipeline_id: str,
    payload: Annotated[PipelineActionRequest | None, Body()] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Enable a valid pipeline (transitions disabled -> draft requiring validation)."""
    return await service.enable_pipeline(
        pipeline_id,
        expected_version=payload.expectedVersion if payload is not None else None,
    )


@router.post(
    "/{pipeline_id}/disable",
    response_model=PipelineResponse,
    status_code=status.HTTP_200_OK,
    summary="Disable a pipeline without destroying configuration or run history",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def disable_pipeline(
    pipeline_id: str,
    payload: Annotated[PipelineActionRequest | None, Body()] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Transition an active pipeline to disabled state."""
    return await service.disable_pipeline(
        pipeline_id,
        expected_version=payload.expectedVersion if payload is not None else None,
    )


@router.post(
    "/{pipeline_id}/archive",
    response_model=PipelineResponse,
    status_code=status.HTTP_200_OK,
    summary="Permanently archive a pipeline in an immutable state",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def archive_pipeline(
    pipeline_id: str,
    payload: Annotated[PipelineActionRequest | None, Body()] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Archive a pipeline permanently while preserving referential integrity."""
    return await service.archive_pipeline(
        pipeline_id,
        expected_version=payload.expectedVersion if payload is not None else None,
    )


@router.get(
    "/{pipeline_id}/cursor",
    response_model=PipelineCursorStateResponse,
    summary="Inspect persisted incremental cursor state for a pipeline",
    responses={
        status.HTTP_200_OK: {"model": PipelineCursorStateResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def get_pipeline_cursor(
    pipeline_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_READ)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineCursorStateResponse:
    """Return authoritative incremental cursor progress for a pipeline."""
    return await service.get_cursor_state(pipeline_id)


@router.post(
    "/{pipeline_id}/cursor/reset",
    response_model=PipelineCursorStateResponse,
    status_code=status.HTTP_200_OK,
    summary="Explicitly reset committed incremental cursor state for a pipeline",
    responses={
        status.HTTP_200_OK: {"model": PipelineCursorStateResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def reset_pipeline_cursor(
    pipeline_id: str,
    payload: Annotated[ResetCursorRequest | None, Body()] = None,
    actor: AuthenticatedActor = Depends(require_permission(PERM_CURSORS_RESET)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> PipelineCursorStateResponse:
    """Deliberately clear committed incremental cursor progress under safety locks."""
    result = await service.reset_cursor_state(
        pipeline_id,
        expected_version=payload.expectedVersion if payload is not None else None,
        reason=payload.reason if payload is not None else None,
    )
    await auth_service.record_audit_best_effort(
        actor_user_id=actor.user_id_str,
        actor_email=actor.user.email,
        actor_type="user",
        event_type="pipeline.cursor_reset",
        target_resource_type="pipeline",
        target_resource_id=str(result.pipelineId),
        outcome="success",
        context={"reason": payload.reason if payload is not None else None},
    )
    return result


@router.delete(
    "/{pipeline_id}",
    response_model=PipelineResponse,
    status_code=status.HTTP_200_OK,
    summary="Retire a pipeline non-destructively (archives to preserve run history compatibility)",
    responses={
        status.HTTP_200_OK: {"model": PipelineResponse},
        status.HTTP_404_NOT_FOUND: {"model": ApiErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ApiErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ApiErrorResponse},
    },
)
async def delete_or_archive_pipeline(
    pipeline_id: str,
    expected_version: Annotated[int | None, Query(alias="expectedVersion", ge=1)] = None,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_PIPELINES_WRITE)),  # noqa: B008
    service: PipelineService = Depends(get_pipeline_service),  # noqa: B008
) -> PipelineResponse:
    """Non-destructively archive the pipeline rather than hard-deleting audit references."""
    return await service.archive_pipeline(pipeline_id, expected_version=expected_version)
