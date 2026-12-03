"""FastAPI application factory and ASGI entrypoint."""

import logging
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.routes.auth import router as auth_router
from app.api.routes.connections import router as connections_router
from app.api.routes.health import router as health_router
from app.api.routes.mappings import router as mappings_router
from app.api.routes.monitoring import router as monitoring_router
from app.api.routes.pipelines import router as pipelines_router
from app.api.routes.runs import router as runs_router
from app.api.routes.schedules import router as schedules_router
from app.api.routes.schemas import router as schemas_router
from app.core.config import Settings, get_settings
from app.core.errors import (
    build_failure_result,
    connection_api_exception_handler,
    credential_exception_handler,
    database_exception_handler,
    http_exception_handler,
    sync_execution_exception_handler,
    unhandled_exception_handler,
    utc_iso_timestamp,
    validation_exception_handler,
)
from app.core.logging import configure_logging
from app.db.errors import DatabaseError
from app.db.pool import DatabaseManager
from app.repositories.auth import AuthRepository, SecurityAuditRepository
from app.repositories.checkpoints import SyncCheckpointRepository
from app.repositories.connections import ConnectionRepository
from app.repositories.credentials import CredentialRepository
from app.repositories.cursors import PipelineCursorRepository
from app.repositories.execution_logs import SyncExecutionLogRepository
from app.repositories.mappings import MappingRepository
from app.repositories.monitoring import MonitoringRepository
from app.repositories.pipelines import PipelineRepository
from app.repositories.schedules import ScheduleRepository
from app.repositories.schemas import SchemaRepository
from app.repositories.sync_runs import SyncRunRepository
from app.schemas.connections import ApiErrorResponse, ConnectionApiError
from app.services.auth_service import AuthService
from app.services.connection_service import ConnectionService
from app.services.connection_test_service import ConnectionTestService
from app.services.credential_encryption import (
    CredentialEncryptionError,
    CredentialEncryptionService,
)
from app.services.discovery.registry import (
    ConnectorDiscovererRegistry,
    create_default_discoverer_registry,
)
from app.services.discovery.service import SchemaDiscoveryService
from app.services.execution.errors import SyncExecutionError
from app.services.execution.extractors import ExtractorRegistry
from app.services.execution.service import SyncExecutionService
from app.services.execution.writers import DestinationWriterRegistry
from app.services.mappings import MappingService
from app.services.monitoring import MonitoringService
from app.services.pipelines import PipelineService
from app.services.scheduling import PipelineSchedulerService
from app.services.testers.registry import (
    ConnectorTesterRegistry,
    create_default_tester_registry,
)

API_DESCRIPTION = """
Backend API for **DataBridge** persistent connection management and connectivity testing.

### Supported Connectors
- `PostgreSQL`
- `MySQL`
- `MongoDB`
- `REST API`
- `CSV`
- `JSON`

### Capabilities
- Persistent connection CRUD (`POST/GET/PUT/DELETE /api/v1/connections`) backed by PostgreSQL
  and AES-256-GCM encrypted credentials (`connection_credentials`).
- Saved connection testing (`POST /api/v1/connections/{connection_id}/test`) using decrypted
  credentials inside backend memory only.
- Stateless transient testing (`POST /api/v1/connections/test`) for all six connector types.

### Deployment Security Boundary
All `/api/v1/*` endpoints enforce server-side session authentication, CSRF protection on
state-changing requests, and role-based access control (`admin`, `operator`, `viewer`).
Shared organizational RBAC does not provide multi-tenant workspace isolation.
""".strip()


class _PayloadTooLargeError(Exception):
    """Internal sentinel raised when streamed request body exceeds max size."""


class RequestSizeLimitMiddleware:
    """ASGI middleware enforcing maximum request body size without buffering unbounded payloads."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        raw_content_length = headers.get(b"content-length")
        if raw_content_length is not None:
            try:
                content_length = int(raw_content_length.decode("ascii"))
            except ValueError:
                content_length = None
            if content_length is not None and content_length > self.max_bytes:
                await self._send_payload_too_large(scope, receive, send)
                return

        bytes_received = 0
        response_started = False

        async def guarded_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message["type"] == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > self.max_bytes:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, tracked_send)
        except _PayloadTooLargeError:
            if not response_started:
                await self._send_payload_too_large(scope, receive, send)

    @staticmethod
    async def _send_payload_too_large(scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        is_test_route = path.startswith("/api/v1/connections") and path.endswith("/test")
        if is_test_route:
            body = build_failure_result(
                message="Request payload exceeds the maximum allowed size.",
                error_code="INVALID_CONFIGURATION",
            ).model_dump(exclude_none=True)
        else:
            body = ApiErrorResponse(
                errorCode="INVALID_CONFIGURATION",
                message="Request payload exceeds the maximum allowed size.",
                timestamp=utc_iso_timestamp(),
            ).model_dump()
        response = JSONResponse(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            content=body,
        )
        await response(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    registry: ConnectorTesterRegistry | None = None,
    database_manager: DatabaseManager | None = None,
    credential_encryption_service: CredentialEncryptionService | None = None,
    discoverer_registry: ConnectorDiscovererRegistry | None = None,
    extractor_registry: ExtractorRegistry | None = None,
    writer_registry: DestinationWriterRegistry | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)
    logger = logging.getLogger("databridge.api")

    resolved_encryption_service = credential_encryption_service
    if resolved_encryption_service is None:
        if resolved_settings.database_enabled or resolved_settings.encryption_configured:
            resolved_encryption_service = CredentialEncryptionService.from_settings(
                resolved_settings
            )

    resolved_db_manager = database_manager or DatabaseManager(resolved_settings)
    instance_id = str(uuid.uuid4())
    host_label = socket.gethostname()[:120]
    worker_lease_seconds = max(30, int(resolved_settings.scheduler_job_lease_seconds))

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await application.state.database_manager.startup()
        if getattr(application.state.database_manager, "is_open", False):
            try:
                await application.state.sync_run_repository.register_worker_instance(
                    instance_id,
                    host_label=host_label,
                    lease_seconds=worker_lease_seconds,
                )
            except Exception as reg_exc:
                logger.debug("Worker instance registration skipped: %s", type(reg_exc).__name__)
            if resolved_settings.execution_auto_recovery_on_startup:
                await application.state.sync_execution_service.recover_interrupted_runs()
            else:
                logger.info("Automatic startup execution recovery is disabled via configuration.")
            await application.state.scheduler_service.start()
        try:
            yield
        finally:
            await application.state.scheduler_service.shutdown()
            await application.state.sync_execution_service.shutdown_active_runs()
            if getattr(application.state.database_manager, "is_open", False):
                try:
                    await application.state.sync_run_repository.stop_worker_instance(instance_id)
                except Exception as stop_exc:
                    logger.debug("Worker instance stop skipped: %s", type(stop_exc).__name__)
            await application.state.database_manager.shutdown()

    docs_url = "/docs" if resolved_settings.enable_api_docs else None
    redoc_url = "/redoc" if resolved_settings.enable_api_docs else None
    openapi_url = "/openapi.json" if resolved_settings.enable_api_docs else None

    application = FastAPI(
        title="DataBridge API",
        version="0.1.0",
        description=API_DESCRIPTION,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )

    resolved_registry = registry or create_default_tester_registry(
        max_file_bytes=resolved_settings.connection_test_max_file_bytes,
        max_rest_response_bytes=resolved_settings.rest_api_max_response_bytes,
    )
    connection_test_service = ConnectionTestService(
        resolved_registry,
        timeout_seconds=resolved_settings.connection_test_timeout_seconds,
    )
    connection_repo = ConnectionRepository(resolved_db_manager)
    credential_repo = CredentialRepository(resolved_db_manager)
    schema_repo = SchemaRepository(resolved_db_manager)
    mapping_repo = MappingRepository(resolved_db_manager)
    pipeline_repo = PipelineRepository(resolved_db_manager)
    sync_run_repo = SyncRunRepository(resolved_db_manager)
    cursor_repo = PipelineCursorRepository(resolved_db_manager)
    checkpoint_repo = SyncCheckpointRepository(resolved_db_manager)
    execution_log_repo = SyncExecutionLogRepository(resolved_db_manager)
    monitoring_repo = MonitoringRepository(resolved_db_manager)
    schedule_repo = ScheduleRepository(resolved_db_manager)
    auth_repo = AuthRepository(resolved_db_manager)
    security_audit_repo = SecurityAuditRepository(resolved_db_manager)
    auth_service = AuthService(
        auth_repo=auth_repo,
        audit_repo=security_audit_repo,
        settings=resolved_settings,
    )
    connection_service = ConnectionService(
        connection_repo=connection_repo,
        credential_repo=credential_repo,
        encryption_service=resolved_encryption_service,
        connection_test_service=connection_test_service,
    )
    resolved_discoverer_registry = discoverer_registry or create_default_discoverer_registry(
        max_file_bytes=resolved_settings.connection_test_max_file_bytes,
        max_rest_response_bytes=resolved_settings.rest_api_max_response_bytes,
    )
    schema_discovery_service = SchemaDiscoveryService(
        connection_repo=connection_repo,
        credential_repo=credential_repo,
        schema_repo=schema_repo,
        encryption_service=resolved_encryption_service,
        discoverer_registry=resolved_discoverer_registry,
        timeout_seconds=resolved_settings.schema_discovery_timeout_seconds,
        max_objects=resolved_settings.schema_discovery_max_objects,
        max_fields_per_object=resolved_settings.schema_discovery_max_fields_per_object,
        default_sample_limit=resolved_settings.schema_discovery_default_sample_limit,
        max_sample_limit=resolved_settings.schema_discovery_max_sample_limit,
    )
    mapping_service = MappingService(
        connection_repo=connection_repo,
        schema_repo=schema_repo,
        mapping_repo=mapping_repo,
        pipeline_repo=pipeline_repo if isinstance(resolved_db_manager, DatabaseManager) else None,
    )
    pipeline_service = PipelineService(
        connection_repo=connection_repo,
        schema_repo=schema_repo,
        mapping_repo=mapping_repo,
        pipeline_repo=pipeline_repo,
        cursor_repo=cursor_repo if isinstance(resolved_db_manager, DatabaseManager) else None,
        sync_run_repo=sync_run_repo if isinstance(resolved_db_manager, DatabaseManager) else None,
        schedule_repo=schedule_repo if isinstance(resolved_db_manager, DatabaseManager) else None,
    )
    sync_execution_service = SyncExecutionService(
        pipeline_repo=pipeline_repo,
        connection_repo=connection_repo,
        credential_repo=credential_repo,
        schema_repo=schema_repo,
        mapping_repo=mapping_repo,
        sync_run_repo=sync_run_repo,
        cursor_repo=cursor_repo,
        checkpoint_repo=checkpoint_repo,
        execution_log_repo=execution_log_repo,
        encryption_service=resolved_encryption_service,
        extractor_registry=extractor_registry,
        writer_registry=writer_registry,
        log_max_context_bytes=resolved_settings.execution_log_max_context_bytes,
        log_max_message_chars=resolved_settings.execution_log_max_message_chars,
        max_concurrent_executions=resolved_settings.scheduler_max_concurrent_executions,
        instance_id=instance_id,
    )
    monitoring_service = MonitoringService(
        sync_run_repo=sync_run_repo,
        checkpoint_repo=checkpoint_repo,
        log_repo=execution_log_repo,
        monitoring_repo=monitoring_repo,
        pipeline_repo=pipeline_repo,
        execution_service=sync_execution_service,
        default_retention_days=resolved_settings.execution_log_retention_days,
        default_cleanup_batch_limit=resolved_settings.execution_log_cleanup_batch_limit,
    )
    scheduler_service = PipelineSchedulerService(
        schedule_repo=schedule_repo,
        pipeline_repo=pipeline_repo,
        connection_repo=connection_repo,
        sync_run_repo=sync_run_repo,
        execution_service=sync_execution_service,
        database_manager=resolved_db_manager,
        scheduler_enabled=resolved_settings.scheduler_enabled,
        poll_interval_seconds=resolved_settings.scheduler_poll_interval_seconds,
        job_lease_seconds=resolved_settings.scheduler_job_lease_seconds,
        lease_renewal_interval_seconds=resolved_settings.scheduler_lease_renewal_interval_seconds,
        batch_size=resolved_settings.scheduler_batch_size,
        max_concurrent_executions=resolved_settings.scheduler_max_concurrent_executions,
        max_dispatch_attempts=resolved_settings.scheduler_max_dispatch_attempts,
        min_interval_seconds=resolved_settings.scheduler_min_interval_seconds,
        max_interval_seconds=resolved_settings.scheduler_max_interval_seconds,
        max_catchup_occurrences=resolved_settings.scheduler_max_catchup_occurrences,
        shutdown_timeout_seconds=resolved_settings.scheduler_shutdown_timeout_seconds,
        instance_id=instance_id,
    )

    application.state.settings = resolved_settings
    application.state.database_manager = resolved_db_manager
    application.state.credential_encryption_service = resolved_encryption_service
    application.state.tester_registry = resolved_registry
    application.state.discoverer_registry = resolved_discoverer_registry
    application.state.connection_test_service = connection_test_service
    application.state.connection_repository = connection_repo
    application.state.credential_repository = credential_repo
    application.state.schema_repository = schema_repo
    application.state.mapping_repository = mapping_repo
    application.state.pipeline_repository = pipeline_repo
    application.state.sync_run_repository = sync_run_repo
    application.state.cursor_repository = cursor_repo
    application.state.checkpoint_repository = checkpoint_repo
    application.state.execution_log_repository = execution_log_repo
    application.state.monitoring_repository = monitoring_repo
    application.state.schedule_repository = schedule_repo
    application.state.auth_repository = auth_repo
    application.state.security_audit_repository = security_audit_repo
    application.state.auth_service = auth_service
    application.state.connection_service = connection_service
    application.state.schema_discovery_service = schema_discovery_service
    application.state.mapping_service = mapping_service
    application.state.pipeline_service = pipeline_service
    application.state.sync_execution_service = sync_execution_service
    application.state.monitoring_service = monitoring_service
    application.state.scheduler_service = scheduler_service

    application.add_middleware(
        RequestSizeLimitMiddleware,
        max_bytes=resolved_settings.api_max_request_bytes,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Accept",
            resolved_settings.auth_csrf_header_name,
        ],
    )

    application.add_exception_handler(ConnectionApiError, connection_api_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(SyncExecutionError, sync_execution_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(DatabaseError, database_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(CredentialEncryptionError, credential_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(Exception, unhandled_exception_handler)

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(connections_router)
    application.include_router(schemas_router)
    application.include_router(mappings_router)
    application.include_router(pipelines_router)
    application.include_router(runs_router)
    application.include_router(monitoring_router)
    application.include_router(schedules_router)

    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn

    cfg = get_settings()
    uvicorn.run(
        "app.main:app",
        host=cfg.api_host,
        port=cfg.api_port,
        reload=cfg.app_env == "development",
        access_log=False,
    )
