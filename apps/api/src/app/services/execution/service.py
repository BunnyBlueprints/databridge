"""Orchestration service for bounded manual execution, checkpoints, retry, and recovery."""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status

from app.core.errors import sanitize_error_message
from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.checkpoints import SyncCheckpointRepository
from app.repositories.connections import ConnectionRecord, ConnectionRepository
from app.repositories.credentials import CredentialRepository
from app.repositories.cursors import PipelineCursorRepository
from app.repositories.execution_logs import SyncExecutionLogRepository
from app.repositories.mappings import MappingRepository
from app.repositories.pipelines import PipelineRepository
from app.repositories.schemas import SchemaRepository
from app.repositories.sync_runs import SyncRunRepository
from app.schemas.connections import (
    ConnectionApiError,
    MongoDbPersistentConfig,
    SqlPersistentConfig,
    normalize_stored_config_for_read,
)
from app.schemas.mappings import MappingResponse
from app.schemas.pipelines import PipelineResponse
from app.schemas.schemas import DiscoveredSchemaResponse, SchemaObjectResponse
from app.schemas.sync_runs import (
    RecoverRunRequest,
    SyncCheckpointListResponse,
    SyncCheckpointResponse,
    SyncRunCounters,
    SyncRunErrorInfo,
    SyncRunErrorPhase,
    SyncRunListResponse,
    SyncRunReliabilityResponse,
    SyncRunResponse,
    SyncRunStatus,
    TransformCatalogResponse,
    TriggerRunRequest,
)
from app.services.connection_service import _collect_secret_tokens
from app.services.connector_capabilities import (
    ConnectorCapabilityRegistry,
    get_connector_capability_registry,
)
from app.services.credential_encryption import (
    CredentialConfigurationError,
    CredentialDecryptionError,
    CredentialEncryptionService,
    StoredCredentialPayload,
)
from app.services.execution.cursor import (
    CursorScalarValue,
    IncrementalCursorWindow,
    build_incremental_extraction_window,
    compare_cursor_values,
    compute_cursor_config_fingerprint,
    compute_next_committed_cursor,
    parse_cursor_scalar,
    read_row_cursor_value,
    validate_cursor_field_compatibility,
)
from app.services.execution.errors import SyncExecutionError
from app.services.execution.extractors import (
    ExtractorContext,
    ExtractorRegistry,
    create_default_extractor_registry,
)
from app.services.execution.observability import (
    EVENT_BATCH_WRITTEN,
    EVENT_CANCEL_REQUESTED,
    EVENT_CHECKPOINT_COMMITTED,
    EVENT_CURSOR_COMMITTED,
    EVENT_EXTRACTION_COMPLETED,
    EVENT_INTERVENTION_ABORTED,
    EVENT_INTERVENTION_REQUIRED,
    EVENT_RECOVERY_BLOCKED,
    EVENT_RECOVERY_CLAIMED,
    EVENT_RECOVERY_RESUMED,
    EVENT_RETRY_RESUMED,
    EVENT_RETRY_SCHEDULED,
    EVENT_RUN_CANCELLED,
    EVENT_RUN_COMPLETED,
    EVENT_RUN_CREATED,
    EVENT_RUN_FAILED,
    EVENT_RUN_STARTED,
    EVENT_SCHEDULE_TRIGGERED,
    EVENT_SINGLE_TX_COMMITTED,
    EVENT_TRANSFORMATION_COMPLETED,
    ExecutionEventRecorder,
)
from app.services.execution.reliability import (
    IdempotencyAssessment,
    RecoveryAssessment,
    RetryPolicy,
    assess_run_recovery,
    build_batch_source_boundary,
    classify_execution_failure,
    compute_checkpoint_idempotency_key,
    compute_retry_delay_seconds,
    compute_snapshot_fingerprint,
    determine_idempotency_strategy,
    parse_resume_keyset_values,
    sleep_with_cancellation,
    summarize_checkpoint_states,
)
from app.services.execution.transform_engine import (
    CompiledMappingPlan,
    compile_mapping_plan,
    list_supported_transform_presets,
)
from app.services.execution.writers import (
    DestinationWriterRegistry,
    WriterContext,
    build_destination_field_type_map,
    create_default_destination_writer_registry,
)
from app.services.pipeline_validation import evaluate_pipeline_configuration

logger = logging.getLogger("databridge.api")

_ACTIVE_LEASE_SECONDS = 120


class _RunCancelledSignal(Exception):
    """Internal control-flow signal raised when cooperative cancellation is detected."""


class _StaleWorkerLeaseSignal(Exception):
    """Internal control-flow signal raised when another worker supersedes a recovery lease."""


@dataclass(frozen=True)
class _PreparedExecutionInputs:
    pipeline: PipelineResponse
    source_connection: ConnectionRecord
    destination_connection: ConnectionRecord
    source_config: SqlPersistentConfig | MongoDbPersistentConfig
    destination_config: SqlPersistentConfig | MongoDbPersistentConfig
    source_schema: DiscoveredSchemaResponse
    destination_schema: DiscoveredSchemaResponse
    source_object: SchemaObjectResponse
    destination_object: SchemaObjectResponse
    mapping: MappingResponse
    plan: CompiledMappingPlan
    extract_fields: list[str]
    source_pk_fields: list[str]
    destination_field_types: dict[str, Any]
    execution_snapshot: dict[str, Any]
    snapshot_fingerprint: str
    idempotency: IdempotencyAssessment
    cursor_window: IncrementalCursorWindow | None = None
    expected_cursor_state_version: int | None = None


def _parse_pipeline_uuid(pipeline_id: str) -> str:
    try:
        return str(uuid.UUID(pipeline_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="PIPELINE_NOT_FOUND",
            message="Pipeline not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


def _parse_run_uuid(run_id: str) -> str:
    try:
        return str(uuid.UUID(run_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="RUN_NOT_FOUND",
            message="Sync run not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


def _extract_legacy_username(record: ConnectionRecord) -> str | None:
    raw = record.config.get("username")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


class SyncExecutionService:
    """Coordinate run validation, durable persistence, checkpointing, retry, and recovery."""

    def __init__(
        self,
        *,
        pipeline_repo: PipelineRepository,
        connection_repo: ConnectionRepository,
        credential_repo: CredentialRepository,
        schema_repo: SchemaRepository,
        mapping_repo: MappingRepository,
        sync_run_repo: SyncRunRepository,
        cursor_repo: PipelineCursorRepository | None = None,
        checkpoint_repo: SyncCheckpointRepository | None = None,
        execution_log_repo: SyncExecutionLogRepository | None = None,
        encryption_service: CredentialEncryptionService | None,
        extractor_registry: ExtractorRegistry | None = None,
        writer_registry: DestinationWriterRegistry | None = None,
        capability_registry: ConnectorCapabilityRegistry | None = None,
        retry_policy: RetryPolicy | None = None,
        log_max_context_bytes: int = 4096,
        log_max_message_chars: int = 500,
        max_concurrent_executions: int | None = None,
        instance_id: str | None = None,
        active_lease_seconds: int = _ACTIVE_LEASE_SECONDS,
        lease_renewal_interval_seconds: float = 30.0,
    ) -> None:
        self._pipeline_repo = pipeline_repo
        self._connection_repo = connection_repo
        self._credential_repo = credential_repo
        self._schema_repo = schema_repo
        self._mapping_repo = mapping_repo
        self._sync_run_repo = sync_run_repo
        self._cursor_repo = cursor_repo
        self._checkpoint_repo = checkpoint_repo
        self._log_repo = execution_log_repo
        self._encryption_service = encryption_service
        self._extractor_registry = extractor_registry or create_default_extractor_registry()
        self._writer_registry = writer_registry or create_default_destination_writer_registry()
        self._capability_registry = capability_registry or get_connector_capability_registry()
        self._default_retry_policy = retry_policy or RetryPolicy()
        self._log_max_context_bytes = log_max_context_bytes
        self._log_max_message_chars = log_max_message_chars
        self._max_concurrent_executions = max_concurrent_executions
        self._instance_id = instance_id or str(uuid.uuid4())
        self._active_lease_seconds = max(2, active_lease_seconds)
        self._lease_renewal_interval_seconds = max(0.2, lease_renewal_interval_seconds)
        self._active_cancel_events: dict[str, asyncio.Event] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}

    def _new_recorder(self, run_id: str, pipeline_id: str) -> ExecutionEventRecorder:
        return ExecutionEventRecorder(
            log_repo=self._log_repo,
            run_id=run_id,
            pipeline_id=pipeline_id,
            max_context_bytes=self._log_max_context_bytes,
            max_message_chars=self._log_max_message_chars,
        )

    def list_supported_transforms(self) -> TransformCatalogResponse:
        """Return the allowlisted transform preset catalog for execution."""
        return list_supported_transform_presets()

    async def recover_interrupted_runs(self, *, wait_for_resumed: bool = False) -> int:
        """Inspect active/interrupted runs on startup, safely resume or require intervention."""
        recovered_count = 0
        try:
            candidate_ids = await self._sync_run_repo.list_recoverable_run_ids()
        except Exception as exc:
            logger.debug("Startup run recovery scan skipped: %s", type(exc).__name__)
            return 0

        resumed_tasks: list[asyncio.Task[None]] = []
        for run_id in candidate_ids:
            claim_id = str(uuid.uuid4())
            try:
                claimed = await self._sync_run_repo.claim_run_for_recovery(
                    run_id,
                    claim_id=claim_id,
                    lease_seconds=self._active_lease_seconds,
                    max_concurrent_executions=self._max_concurrent_executions,
                    owner_instance_id=self._instance_id,
                )
            except DatabaseConflictError as exc:
                if getattr(exc, "error_code", "") == "GLOBAL_CONCURRENCY_LIMIT_REACHED":
                    logger.info(
                        "Startup recovery deferred run_id=%s: global concurrency limit saturated.",
                        run_id,
                    )
                    continue
                raise
            if claimed is None:
                continue

            recovered_count += 1
            checkpoints: list[SyncCheckpointResponse] = []
            if self._checkpoint_repo is not None:
                await self._checkpoint_repo.promote_processing_to_ambiguous(run_id)
                checkpoints = await self._checkpoint_repo.get_all_by_run(run_id)

            # Respect explicit cooperative cancellation requested before crash
            if claimed.cancelRequestedAt is not None:
                counters = summarize_counters_only(checkpoints) if checkpoints else claimed.counters
                await self._sync_run_repo.finalize_run(
                    run_id,
                    status="cancelled",
                    counters=counters,
                    duration_ms=claimed.durationMs or 0,
                    error=None,
                    cursor_after=claimed.cursorBefore,
                    cursor_advanced=False,
                    expected_claim_id=claim_id,
                )
                continue

            if not checkpoints:
                await self._sync_run_repo.finalize_run(
                    run_id,
                    status="failed",
                    counters=claimed.counters,
                    duration_ms=claimed.durationMs or 0,
                    error=SyncRunErrorInfo(
                        code="PROCESS_INTERRUPTED",
                        message=(
                            "Execution process terminated before completion and did not finish "
                            "cleanly."
                        ),
                        phase="lifecycle",
                    ),
                    cursor_after=claimed.cursorBefore,
                    cursor_advanced=False,
                    expected_claim_id=claim_id,
                )
                rec = self._new_recorder(run_id, str(claimed.pipelineId))
                await rec.init_sequence_from_db()
                await rec.record(
                    severity="ERROR",
                    event_code=EVENT_RUN_FAILED,
                    phase="recovery",
                    message="Orphaned run failed on startup without persisted checkpoints.",
                    context={"errorCode": "PROCESS_INTERRUPTED"},
                    flush_now=True,
                )
                continue

            rec = self._new_recorder(run_id, str(claimed.pipelineId))
            await rec.init_sequence_from_db()
            await rec.record(
                severity="WARNING",
                event_code=EVENT_RECOVERY_CLAIMED,
                phase="recovery",
                message="Claimed interrupted sync run during startup recovery.",
                context={"recoveryCount": claimed.recoveryCount, "checkpoints": len(checkpoints)},
                flush_now=True,
            )

            pipeline = await self._pipeline_repo.get_by_id(str(claimed.pipelineId))
            dst_conn = (
                await self._connection_repo.get_by_id(str(claimed.destinationConnectionId))
                if pipeline is not None
                else None
            )
            dst_obj = (
                await self._schema_repo.get_object_by_key(
                    str(claimed.destinationConnectionId),
                    claimed.destinationObjectKey,
                )
                if pipeline is not None
                else None
            )
            src_obj = (
                await self._schema_repo.get_object_by_key(
                    str(claimed.sourceConnectionId),
                    claimed.sourceObjectKey,
                )
                if pipeline is not None
                else None
            )
            cursor_ctype = None
            if pipeline is not None and claimed.cursorFieldPath and src_obj is not None:
                cfield = next(
                    (f for f in src_obj.fields if f.fieldPath == claimed.cursorFieldPath),
                    None,
                )
                if cfield is not None:
                    cursor_ctype = cfield.canonicalType

            dst_type = (
                dst_conn.connector_type
                if dst_conn is not None
                else claimed.destinationConnectorType
            )
            idempotency = determine_idempotency_strategy(
                connector_type=dst_type or "PostgreSQL",
                write_strategy=claimed.writeStrategy,
                conflict_key_fields=list(
                    pipeline.writeConfig.conflictKeyFields
                    if pipeline is not None
                    else claimed.executionSnapshot.get("conflictKeyFields", [])
                ),
                conflict_behavior=(
                    pipeline.writeConfig.conflictBehavior
                    if pipeline is not None
                    else claimed.executionSnapshot.get("conflictBehavior", "fail")
                ),
                destination_fields=dst_obj.fields if dst_obj is not None else None,
                mapped_dest_columns=list(claimed.executionSnapshot.get("destinationColumns", [])),
            )
            recovery = assess_run_recovery(
                run=claimed,
                checkpoints=checkpoints,
                pipeline=pipeline,
                idempotency=idempotency,
                destination_connector_type=dst_type,
                cursor_canonical_type=cursor_ctype,
            )

            if recovery.ambiguous_checkpoints or not recovery.can_resume:
                if recovery.ambiguous_checkpoints:
                    reason = recovery.blocking_reason or (
                        f"Batch #{recovery.ambiguous_checkpoints[0].sequenceNo} write outcome is "
                        f"ambiguous under '{idempotency.strategy}'. "
                        + (
                            "Idempotent replay is safe via explicit recovery resume."
                            if recovery.replay_safe
                            else "Replay is unsafe; manual destination reconciliation required."
                        )
                    )
                    await self._sync_run_repo.mark_intervention_required(
                        run_id,
                        counters=recovery.reconstructed_counters,
                        duration_ms=claimed.durationMs or 0,
                        error=SyncRunErrorInfo(
                            code="AMBIGUOUS_WRITE_OUTCOME",
                            message=reason[:500],
                            phase="write",
                        ),
                        intervention_reason=reason,
                        expected_claim_id=claim_id,
                    )
                    await rec.record(
                        severity="WARNING",
                        event_code=EVENT_INTERVENTION_REQUIRED,
                        phase="recovery",
                        message=reason,
                        context={
                            "ambiguousSeq": recovery.ambiguous_checkpoints[0].sequenceNo,
                            "replaySafe": recovery.replay_safe,
                        },
                        flush_now=True,
                    )
                else:
                    await self._sync_run_repo.finalize_run(
                        run_id,
                        status="failed",
                        counters=recovery.reconstructed_counters,
                        duration_ms=claimed.durationMs or 0,
                        error=SyncRunErrorInfo(
                            code="RECOVERY_BLOCKED",
                            message=(
                                recovery.blocking_reason
                                or "Interrupted run cannot safely resume automatically."
                            )[:500],
                            phase="lifecycle",
                        ),
                        cursor_after=claimed.cursorBefore,
                        cursor_advanced=False,
                        expected_claim_id=claim_id,
                    )
                    await rec.record(
                        severity="ERROR",
                        event_code=EVENT_RECOVERY_BLOCKED,
                        phase="recovery",
                        message=recovery.blocking_reason or "Recovery blocked.",
                        context={"idempotencyMode": idempotency.strategy},
                        flush_now=True,
                    )
                continue

            # Clean interruption between committed batches / retry_pending -> auto-resume safely!
            try:
                assert pipeline is not None
                self._enforce_pipeline_lifecycle(pipeline, expected_version=None)
                prepared = await self._prepare_execution_inputs(pipeline)
            except Exception as prep_exc:
                safe_msg = sanitize_error_message(
                    str(prep_exc),
                    "Pipeline configuration no longer permits safe recovery.",
                )
                await self._sync_run_repo.mark_intervention_required(
                    run_id,
                    counters=recovery.reconstructed_counters,
                    duration_ms=claimed.durationMs or 0,
                    error=SyncRunErrorInfo(
                        code="RECOVERY_PREFLIGHT_FAILED",
                        message=safe_msg[:500],
                        phase="plan",
                    ),
                    intervention_reason=safe_msg,
                    expected_claim_id=claim_id,
                )
                continue

            await self._sync_run_repo.update_resumed_state(
                run_id,
                claim_id=claim_id,
                resumed_from_seq=recovery.last_committed_sequence or None,
                counters=recovery.reconstructed_counters,
                idempotency_mode=idempotency.strategy,
                metadata_patch={"lastAutoRecovered": True},
                lease_seconds=_ACTIVE_LEASE_SECONDS,
            )
            await rec.record(
                severity="INFO",
                event_code=EVENT_RECOVERY_RESUMED,
                phase="recovery",
                message=(
                    f"Auto-resuming interrupted sync run from checkpoint "
                    f"#{recovery.last_committed_sequence}."
                ),
                context={
                    "resumedFromCheckpointSeq": recovery.last_committed_sequence,
                    "recoveryCount": claimed.recoveryCount,
                },
                flush_now=True,
            )
            cancel_event = asyncio.Event()
            self._active_cancel_events[run_id] = cancel_event
            task = asyncio.create_task(
                self._execute_run_task(
                    run_id,
                    prepared,
                    cancel_event,
                    worker_claim_id=claim_id,
                    initial_checkpoints=checkpoints,
                    initial_recovery=recovery,
                    initial_retry_attempt=claimed.retryAttempt,
                    initial_run=claimed,
                ),
                name=f"sync-recover-{run_id}",
            )
            self._active_tasks[run_id] = task
            resumed_tasks.append(task)
            logger.info(
                "Auto-resuming interrupted sync run: run_id=%s from_checkpoint=%d",
                run_id,
                recovery.last_committed_sequence,
            )

        if wait_for_resumed and resumed_tasks:
            await asyncio.gather(*resumed_tasks, return_exceptions=True)

        return recovered_count

    async def shutdown_active_runs(self) -> None:
        """Request cooperative stop on active tasks and wait briefly before shutdown."""
        for ev in self._active_cancel_events.values():
            ev.set()
        tasks = list(self._active_tasks.values())
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=5.0)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def list_runs(
        self,
        pipeline_id: str,
        *,
        status_filter: SyncRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SyncRunListResponse:
        """List execution history for an existing pipeline."""
        canonical_pipeline_id = _parse_pipeline_uuid(pipeline_id)
        if await self._pipeline_repo.get_by_id(canonical_pipeline_id) is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        items, total = await self._sync_run_repo.list_by_pipeline(
            canonical_pipeline_id,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )
        return SyncRunListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_run(self, run_id: str) -> SyncRunResponse:
        """Fetch one durable sync run record by UUID."""
        canonical_id = _parse_run_uuid(run_id)
        run = await self._sync_run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return run

    async def list_run_checkpoints(
        self,
        run_id: str,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> SyncCheckpointListResponse:
        """Return paginated checkpoint history for an existing sync run."""
        canonical_id = _parse_run_uuid(run_id)
        if await self._sync_run_repo.get_by_id(canonical_id) is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if self._checkpoint_repo is None:
            return SyncCheckpointListResponse(items=[], total=0, limit=limit, offset=offset)
        items, total = await self._checkpoint_repo.list_by_run(
            canonical_id, limit=limit, offset=offset
        )
        return SyncCheckpointListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_run_reliability(self, run_id: str) -> SyncRunReliabilityResponse:
        """Compute authoritative reliability diagnostics and recovery eligibility for a run."""
        canonical_id = _parse_run_uuid(run_id)
        run = await self._sync_run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        checkpoints = (
            await self._checkpoint_repo.get_all_by_run(canonical_id)
            if self._checkpoint_repo is not None
            else []
        )
        counts = summarize_checkpoint_states(checkpoints)

        pipeline = await self._pipeline_repo.get_by_id(str(run.pipelineId))
        dst_conn = await self._connection_repo.get_by_id(str(run.destinationConnectionId))
        dst_obj = await self._schema_repo.get_object_by_key(
            str(run.destinationConnectionId),
            run.destinationObjectKey,
        )
        src_obj = await self._schema_repo.get_object_by_key(
            str(run.sourceConnectionId),
            run.sourceObjectKey,
        )
        cursor_ctype = None
        if run.cursorFieldPath and src_obj is not None:
            cf = next((f for f in src_obj.fields if f.fieldPath == run.cursorFieldPath), None)
            if cf is not None:
                cursor_ctype = cf.canonicalType

        dst_type = dst_conn.connector_type if dst_conn is not None else run.destinationConnectorType
        idempotency = determine_idempotency_strategy(
            connector_type=dst_type or "PostgreSQL",
            write_strategy=run.writeStrategy,
            conflict_key_fields=list(
                pipeline.writeConfig.conflictKeyFields
                if pipeline is not None
                else run.executionSnapshot.get("conflictKeyFields", [])
            ),
            conflict_behavior=(
                pipeline.writeConfig.conflictBehavior
                if pipeline is not None
                else run.executionSnapshot.get("conflictBehavior", "fail")
            ),
            destination_fields=dst_obj.fields if dst_obj is not None else None,
            mapped_dest_columns=list(run.executionSnapshot.get("destinationColumns", [])),
        )
        recovery = assess_run_recovery(
            run=run,
            checkpoints=checkpoints,
            pipeline=pipeline,
            idempotency=idempotency,
            destination_connector_type=dst_type,
            cursor_canonical_type=cursor_ctype,
        )

        lease_info = await self._sync_run_repo.get_recovery_lease_info(canonical_id)
        now = datetime.now(UTC)
        has_db_lease = bool(
            lease_info is not None
            and lease_info[0] is not None
            and lease_info[1] is not None
            and lease_info[1] > now
        )
        active_lease = (
            run.status in ("pending", "running", "retrying", "recovering") and has_db_lease
        ) or canonical_id in self._active_tasks

        can_resume = recovery.can_resume and not active_lease
        blocking_reason = recovery.blocking_reason
        if active_lease and run.status in ("pending", "running", "retrying", "recovering"):
            can_resume = False
            blocking_reason = "An active execution or recovery worker holds the run lease."

        return SyncRunReliabilityResponse(
            runId=run.id,
            pipelineId=run.pipelineId,
            runStatus=run.status,
            idempotencyMode=idempotency.strategy,
            replaySafe=recovery.replay_safe,
            canResume=can_resume,
            canAbort=recovery.can_abort,
            blockingReason=blocking_reason,
            retryAttempt=run.retryAttempt,
            maxRetries=run.maxRetries,
            nextRetryAt=run.nextRetryAt,
            lastRetryErrorCode=run.lastRetryErrorCode,
            recoveryCount=run.recoveryCount,
            activeRecoveryLease=active_lease,
            resumedFromCheckpointSeq=run.resumedFromCheckpointSeq,
            lastResumedAt=run.lastResumedAt,
            interventionReason=run.interventionReason,
            checkpointCounts=counts,
        )

    async def recover_run(
        self,
        run_id: str,
        payload: RecoverRunRequest | None = None,
        *,
        actor_user_id: str | None = None,
        actor_label: str | None = None,
    ) -> SyncRunResponse:
        """Execute backend-validated operator recovery (safe resume/replay or abort)."""
        canonical_id = _parse_run_uuid(run_id)
        req = payload or RecoverRunRequest()
        effective_actor = actor_label or req.actor or "operator"
        run = await self._sync_run_repo.get_by_id(canonical_id)
        if run is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        if run.status in ("completed", "cancelled"):
            raise ConnectionApiError(
                error_code="RUN_ALREADY_TERMINAL",
                message=f"Sync run '{run.id}' is already in terminal state '{run.status}'.",
                http_status=status.HTTP_409_CONFLICT,
            )

        reliability = await self.get_run_reliability(canonical_id)
        checkpoints = (
            await self._checkpoint_repo.get_all_by_run(canonical_id)
            if self._checkpoint_repo is not None
            else []
        )

        if req.action == "abort":
            if run.status in ("running", "recovering") and canonical_id in self._active_tasks:
                return await self.cancel_run(
                    canonical_id,
                    reason=req.reason or "Aborted via operator recovery action.",
                    actor_user_id=actor_user_id,
                )
            counters = summarize_counters_only(checkpoints) if checkpoints else run.counters
            finalized = await self._sync_run_repo.finalize_run(
                canonical_id,
                status="cancelled",
                counters=counters,
                duration_ms=run.durationMs or 0,
                error=SyncRunErrorInfo(
                    code="INTERVENTION_ABORTED",
                    message=(req.reason or "Run intervention aborted safely by operator.")[:500],
                    phase="lifecycle",
                ),
                cursor_after=run.cursorBefore,
                cursor_advanced=False,
                metadata_patch={
                    "interventionAction": "abort",
                    "interventionActor": effective_actor,
                    "interventionReason": req.reason or "Aborted during manual intervention",
                },
            )
            logger.info(
                "Sync run aborted during intervention: run_id=%s actor=%s",
                canonical_id,
                effective_actor,
            )
            rec_abort = self._new_recorder(canonical_id, str(run.pipelineId))
            await rec_abort.init_sequence_from_db()
            await rec_abort.record(
                severity="WARNING",
                event_code=EVENT_INTERVENTION_ABORTED,
                phase="recovery",
                message=req.reason or "Run intervention aborted safely by operator.",
                context={"actor": effective_actor},
                flush_now=True,
            )
            return finalized or await self.get_run(canonical_id)

        # action == 'resume'
        if reliability.activeRecoveryLease:
            raise ConnectionApiError(
                error_code="RECOVERY_ALREADY_IN_PROGRESS",
                message="Another execution or recovery worker holds an active lease for this run.",
                http_status=status.HTTP_409_CONFLICT,
            )

        if not reliability.canResume:
            err_code = (
                "UNSAFE_RECOVERY_REPLAY"
                if (not reliability.replaySafe and reliability.checkpointCounts.ambiguous > 0)
                else "RECOVERY_NOT_ELIGIBLE"
            )
            raise ConnectionApiError(
                error_code=err_code,
                message=reliability.blockingReason or "This run cannot safely resume execution.",
                http_status=status.HTTP_409_CONFLICT,
            )

        pipeline = await self._pipeline_repo.get_by_id(str(run.pipelineId))
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline referenced by this run no longer exists.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        self._enforce_pipeline_lifecycle(pipeline, expected_version=None)
        prepared = await self._prepare_execution_inputs(pipeline)

        claim_id = str(uuid.uuid4())
        claimed = await self._sync_run_repo.claim_run_for_recovery(
            canonical_id,
            claim_id=claim_id,
            lease_seconds=self._active_lease_seconds,
            allow_from_statuses=(
                "intervention_required",
                "failed",
                "retrying",
                "pending",
                "running",
                "recovering",
            ),
            max_concurrent_executions=self._max_concurrent_executions,
            owner_instance_id=self._instance_id,
            recovered_by_user_id=actor_user_id,
            recovered_by_type="user" if actor_user_id else "system",
        )
        if claimed is None:
            raise ConnectionApiError(
                error_code="RECOVERY_ALREADY_IN_PROGRESS",
                message="Another recovery worker already claimed this sync run.",
                http_status=status.HTTP_409_CONFLICT,
            )

        if self._checkpoint_repo is not None:
            await self._checkpoint_repo.promote_processing_to_ambiguous(canonical_id)
            checkpoints = await self._checkpoint_repo.get_all_by_run(canonical_id)

        cursor_ctype = (
            prepared.cursor_window.canonical_type if prepared.cursor_window is not None else None
        )
        recovery = assess_run_recovery(
            run=claimed,
            checkpoints=checkpoints,
            pipeline=pipeline,
            idempotency=prepared.idempotency,
            destination_connector_type=prepared.destination_connection.connector_type,
            cursor_canonical_type=cursor_ctype,
        )
        if not recovery.can_resume:
            await self._sync_run_repo.release_recovery_claim(canonical_id, claim_id=claim_id)
            raise ConnectionApiError(
                error_code="UNSAFE_RECOVERY_REPLAY",
                message=recovery.blocking_reason or "Run is not safe to resume.",
                http_status=status.HTTP_409_CONFLICT,
            )

        await self._sync_run_repo.update_resumed_state(
            canonical_id,
            claim_id=claim_id,
            resumed_from_seq=recovery.last_committed_sequence or None,
            counters=recovery.reconstructed_counters,
            idempotency_mode=prepared.idempotency.strategy,
            metadata_patch={
                "lastManualRecoveryActor": effective_actor,
                "lastManualRecoveryReason": req.reason or "Manual safe resume",
            },
            lease_seconds=_ACTIVE_LEASE_SECONDS,
        )

        rec_manual = self._new_recorder(canonical_id, str(run.pipelineId))
        await rec_manual.init_sequence_from_db()
        await rec_manual.record(
            severity="INFO",
            event_code=EVENT_RECOVERY_RESUMED,
            phase="recovery",
            message=(
                f"Operator recovery resumed sync run from checkpoint "
                f"#{recovery.last_committed_sequence}."
            ),
            context={
                "actor": effective_actor,
                "resumedFromCheckpointSeq": recovery.last_committed_sequence,
                "recoveryCount": claimed.recoveryCount,
            },
            flush_now=True,
        )
        cancel_event = asyncio.Event()
        self._active_cancel_events[canonical_id] = cancel_event
        task = asyncio.create_task(
            self._execute_run_task(
                canonical_id,
                prepared,
                cancel_event,
                worker_claim_id=claim_id,
                initial_checkpoints=checkpoints,
                initial_recovery=recovery,
                initial_retry_attempt=claimed.retryAttempt,
                initial_run=claimed,
            ),
            name=f"sync-recover-{canonical_id}",
        )
        self._active_tasks[canonical_id] = task
        logger.info(
            "Manual recovery resumed sync run: run_id=%s actor=%s from_seq=%d",
            canonical_id,
            req.actor or "operator",
            recovery.last_committed_sequence,
        )

        if req.waitForCompletion:
            await task
            return await self.get_run(canonical_id)

        await asyncio.sleep(0)
        return await self.get_run(canonical_id)

    async def cancel_run(
        self,
        run_id: str,
        *,
        reason: str | None = None,
        actor_user_id: str | None = None,
    ) -> SyncRunResponse:
        """Request cooperative cancellation for a pending, active, or awaiting run."""
        canonical_id = _parse_run_uuid(run_id)
        existing = await self._sync_run_repo.get_by_id(canonical_id)
        if existing is None:
            raise ConnectionApiError(
                error_code="RUN_NOT_FOUND",
                message="Sync run not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        updated = await self._sync_run_repo.request_cancel(
            canonical_id, cancelled_by_user_id=actor_user_id
        )
        cancel_ev = self._active_cancel_events.get(canonical_id)
        if cancel_ev is not None:
            cancel_ev.set()

        if reason:
            logger.info("Cancellation requested for run_id=%s", canonical_id)
        rec_cancel = self._new_recorder(canonical_id, str(existing.pipelineId))
        await rec_cancel.init_sequence_from_db()
        await rec_cancel.record(
            severity="WARNING",
            event_code=EVENT_CANCEL_REQUESTED,
            phase="lifecycle",
            message=reason or "Cooperative cancellation requested.",
            context={"previousStatus": existing.status},
            flush_now=True,
        )
        refreshed = await self._sync_run_repo.get_by_id(canonical_id)
        if refreshed is not None:
            return refreshed
        if updated is not None:
            return updated
        return existing

    def build_execution_metadata(
        self,
        pipeline: PipelineResponse,
        prepared: _PreparedExecutionInputs,
    ) -> dict[str, Any]:
        """Build safe initial execution metadata snapshot for manual or scheduled runs."""
        return {
            "commitPerBatch": pipeline.writeConfig.commitPerBatch,
            "conflictBehavior": pipeline.writeConfig.conflictBehavior,
            "syncMode": pipeline.syncMode,
            "idempotencyMode": prepared.idempotency.strategy,
            "replaySafe": prepared.idempotency.replay_safe,
            "maxRetries": pipeline.syncConfig.maxRetries,
            **(
                {
                    "lookbackWindowSeconds": prepared.cursor_window.lookback_window_seconds,
                    "cursorFilterOperator": prepared.cursor_window.filter_operator,
                    "isFirstIncrementalRun": prepared.cursor_window.is_first_run,
                }
                if prepared.cursor_window is not None
                else {}
            ),
        }

    async def validate_pipeline_for_execution(
        self,
        pipeline: PipelineResponse,
        *,
        expected_version: int | None = None,
    ) -> _PreparedExecutionInputs:
        """Validate lifecycle, connector capability, schema/mapping, and compile plan."""
        self._enforce_pipeline_lifecycle(pipeline, expected_version=expected_version)
        return await self._prepare_execution_inputs(pipeline)

    async def launch_persisted_run(
        self,
        created: SyncRunResponse,
        pipeline: PipelineResponse,
        prepared: _PreparedExecutionInputs,
        *,
        wait_for_completion: bool = False,
    ) -> SyncRunResponse:
        """Record creation events and launch an already-persisted pending sync run."""
        hydrated = created.model_copy(update={"pipelineName": pipeline.name})
        run_id_str = str(hydrated.id)
        rec = self._new_recorder(run_id_str, str(pipeline.id))
        if hydrated.triggerType == "scheduled":
            await rec.record(
                severity="INFO",
                event_code=EVENT_SCHEDULE_TRIGGERED,
                phase="schedule",
                message=(
                    f"Scheduled occurrence dispatched run for pipeline '{pipeline.name}' "
                    f"(v{pipeline.pipelineVersion})."
                ),
                context={
                    "scheduleId": str(hydrated.scheduleId) if hydrated.scheduleId else None,
                    "scheduledJobId": (
                        str(hydrated.scheduledJobId) if hydrated.scheduledJobId else None
                    ),
                    "scheduledFor": hydrated.scheduledFor,
                    "dispatchDelayMs": hydrated.dispatchDelayMs,
                },
                flush_now=False,
            )
        await rec.record(
            severity="INFO",
            event_code=EVENT_RUN_CREATED,
            phase="lifecycle",
            message=(
                f"Created {hydrated.triggerType} {pipeline.syncMode} sync run for pipeline "
                f"'{pipeline.name}' (v{pipeline.pipelineVersion})."
            ),
            context={
                "triggerType": hydrated.triggerType,
                "syncMode": pipeline.syncMode,
                "writeStrategy": pipeline.writeStrategy,
                "batchSize": pipeline.syncConfig.batchSize,
                "maxRetries": pipeline.syncConfig.maxRetries,
                "idempotencyMode": prepared.idempotency.strategy,
            },
            flush_now=True,
        )
        cancel_event = asyncio.Event()
        self._active_cancel_events[run_id_str] = cancel_event
        task = asyncio.create_task(
            self._execute_run_task(run_id_str, prepared, cancel_event),
            name=f"sync-run-{run_id_str}",
        )
        self._active_tasks[run_id_str] = task

        if wait_for_completion:
            await task
            return await self.get_run(run_id_str)

        # Yield once so fast local tasks or immediate state checks settle cleanly.
        await asyncio.sleep(0)
        return await self.get_run(run_id_str)

    async def trigger_run(
        self,
        pipeline_id: str,
        payload: TriggerRunRequest | None = None,
        *,
        actor_user_id: str | None = None,
    ) -> SyncRunResponse:
        """Validate eligibility, snapshot pipeline config, persist pending run, and start."""
        req = payload or TriggerRunRequest()
        canonical_pipeline_id = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._pipeline_repo.get_by_id(canonical_pipeline_id)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        prepared = await self.validate_pipeline_for_execution(
            pipeline, expected_version=req.expectedVersion
        )
        created = await self._sync_run_repo.create_pending_run(
            pipeline_id=str(pipeline.id),
            pipeline_version=pipeline.pipelineVersion,
            mapping_id=str(prepared.mapping.id),
            mapping_version=prepared.mapping.mappingVersion,
            trigger_type="manual",
            sync_mode=pipeline.syncMode,
            write_strategy=pipeline.writeStrategy,
            source_connection_id=str(pipeline.sourceConnectionId),
            source_object_key=pipeline.sourceObjectKey,
            destination_connection_id=str(pipeline.destinationConnectionId),
            destination_object_key=pipeline.destinationObjectKey,
            execution_snapshot=prepared.execution_snapshot,
            execution_metadata=self.build_execution_metadata(pipeline, prepared),
            cursor_strategy=(
                prepared.cursor_window.strategy if prepared.cursor_window is not None else None
            ),
            cursor_field_path=(
                prepared.cursor_window.field_path if prepared.cursor_window is not None else None
            ),
            cursor_before=(
                prepared.cursor_window.prior_committed_cursor_str
                if prepared.cursor_window is not None
                else None
            ),
            max_retries=pipeline.syncConfig.maxRetries,
            idempotency_mode=prepared.idempotency.strategy,
            max_concurrent_executions=self._max_concurrent_executions,
            owner_instance_id=self._instance_id,
            initiated_by_user_id=actor_user_id,
            initiated_by_type="user" if actor_user_id else "system",
        )
        return await self.launch_persisted_run(
            created,
            pipeline,
            prepared,
            wait_for_completion=req.waitForCompletion,
        )

    def _enforce_pipeline_lifecycle(
        self,
        pipeline: PipelineResponse,
        *,
        expected_version: int | None,
    ) -> None:
        if pipeline.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot be executed.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if pipeline.status == "disabled" or not pipeline.isEnabled:
            raise ConnectionApiError(
                error_code="PIPELINE_DISABLED",
                message="Pipeline is disabled. Enable the pipeline before executing a run.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if pipeline.status != "ready":
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_READY",
                message=(
                    "Pipeline must be validated and in 'ready' status before execution "
                    f"(current status: '{pipeline.status}')."
                ),
                http_status=status.HTTP_409_CONFLICT,
            )
        if expected_version is not None and expected_version != pipeline.pipelineVersion:
            raise ConnectionApiError(
                error_code="PIPELINE_VERSION_CONFLICT",
                message="Pipeline version mismatch; reload the latest pipeline definition.",
                http_status=status.HTTP_409_CONFLICT,
            )

    async def _prepare_execution_inputs(
        self,
        pipeline: PipelineResponse,
    ) -> _PreparedExecutionInputs:
        src_conn_id = str(pipeline.sourceConnectionId)
        dst_conn_id = str(pipeline.destinationConnectionId)

        src_conn = await self._connection_repo.get_by_id(src_conn_id)
        dst_conn = await self._connection_repo.get_by_id(dst_conn_id)
        if src_conn is None or dst_conn is None:
            raise ConnectionApiError(
                error_code="PIPELINE_VALIDATION_FAILED",
                message="Source or destination connection referenced by this pipeline is missing.",
                http_status=status.HTTP_409_CONFLICT,
            )

        self._require_connector_execution_supported(
            src_conn.connector_type,
            role="Source",
            sync_mode=pipeline.syncMode,
            require_extract=True,
        )
        self._require_connector_execution_supported(
            dst_conn.connector_type,
            role="Destination",
            sync_mode=pipeline.syncMode,
            require_write=True,
        )

        src_schema = await self._schema_repo.get_latest_by_connection_id(
            src_conn_id,
            include_objects=False,
        )
        dst_schema = await self._schema_repo.get_latest_by_connection_id(
            dst_conn_id,
            include_objects=False,
        )
        src_obj = (
            await self._schema_repo.get_object_by_key(src_conn_id, pipeline.sourceObjectKey)
            if src_schema is not None
            else None
        )
        dst_obj = (
            await self._schema_repo.get_object_by_key(dst_conn_id, pipeline.destinationObjectKey)
            if dst_schema is not None
            else None
        )
        mapping = await self._mapping_repo.get_by_id(str(pipeline.mappingId))

        evaluation = evaluate_pipeline_configuration(
            pipeline=pipeline,
            source_connection=src_conn,
            destination_connection=dst_conn,
            source_schema=src_schema,
            destination_schema=dst_schema,
            source_object=src_obj,
            destination_object=dst_obj,
            mapping=mapping,
            capability_registry=self._capability_registry,
        )
        if not evaluation.summary.isValid:
            first_msg = (
                evaluation.summary.issues[0].message
                if evaluation.summary.issues
                else "Pipeline configuration failed pre-execution validation."
            )
            raise ConnectionApiError(
                error_code="PIPELINE_VALIDATION_FAILED",
                message=f"Pipeline cannot run until validation succeeds: {first_msg}",
                http_status=status.HTTP_409_CONFLICT,
            )

        assert src_schema is not None
        assert dst_schema is not None
        assert src_obj is not None
        assert dst_obj is not None
        assert mapping is not None

        plan = compile_mapping_plan(
            rules=mapping.rules,
            source_object=src_obj,
            destination_object=dst_obj,
        )

        src_cfg = self._normalize_runtime_config(src_conn, role="Source")
        dst_cfg = self._normalize_runtime_config(dst_conn, role="Destination")
        src_pks = [f.fieldPath for f in src_obj.fields if f.primaryKey]
        dst_types = build_destination_field_type_map(dst_obj.fields)

        idempotency = determine_idempotency_strategy(
            connector_type=dst_conn.connector_type,
            write_strategy=pipeline.writeStrategy,
            conflict_key_fields=list(pipeline.writeConfig.conflictKeyFields),
            conflict_behavior=pipeline.writeConfig.conflictBehavior,
            destination_fields=dst_obj.fields,
            mapped_dest_columns=list(plan.destination_columns),
        )

        extract_fields = list(plan.required_source_fields)
        for pk in src_pks:
            if pk not in extract_fields:
                extract_fields.append(pk)

        cursor_window: IncrementalCursorWindow | None = None
        expected_cursor_state_version: int | None = None

        if pipeline.syncMode == "incremental":
            cursor_field_path = pipeline.syncConfig.cursorFieldPath
            cursor_strategy = pipeline.syncConfig.cursorStrategy
            if not cursor_field_path or not cursor_strategy:
                raise SyncExecutionError(
                    error_code="INCREMENTAL_CURSOR_REQUIRED",
                    message="Incremental pipeline requires cursorFieldPath and cursorStrategy.",
                    phase="plan",
                    http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
            cursor_field = next(
                (f for f in src_obj.fields if f.fieldPath == cursor_field_path),
                None,
            )
            if cursor_field is None:
                raise ConnectionApiError(
                    error_code="PIPELINE_VALIDATION_FAILED",
                    message=(
                        f"Configured cursor field '{cursor_field_path}' no longer exists "
                        "in source schema."
                    ),
                    http_status=status.HTTP_409_CONFLICT,
                )
            validate_cursor_field_compatibility(
                strategy=cursor_strategy,
                canonical_type=cursor_field.canonicalType,
                nullable=cursor_field.nullable,
                field_path=cursor_field_path,
            )
            cursor_fp = compute_cursor_config_fingerprint(pipeline)
            stored_cursor = (
                await self._cursor_repo.get_by_pipeline_id(str(pipeline.id))
                if self._cursor_repo is not None
                else None
            )
            if (
                stored_cursor is not None
                and stored_cursor.last_committed_cursor is not None
                and stored_cursor.cursor_config_fingerprint != cursor_fp
            ):
                raise ConnectionApiError(
                    error_code="CURSOR_CONFIGURATION_MISMATCH",
                    message=(
                        "Pipeline stream, cursor, or write configuration changed since the last "
                        "committed incremental cursor. Reset the incremental cursor explicitly "
                        "before resuming incremental runs."
                    ),
                    http_status=status.HTTP_409_CONFLICT,
                )
            expected_cursor_state_version = (
                stored_cursor.state_version if stored_cursor is not None else None
            )
            cursor_window = build_incremental_extraction_window(
                pipeline=pipeline,
                cursor_canonical_type=cursor_field.canonicalType,
                stored_cursor_raw=(
                    stored_cursor.last_committed_cursor if stored_cursor is not None else None
                ),
                lookback_window_seconds=pipeline.syncConfig.lookbackWindowSeconds,
                cursor_config_fingerprint=cursor_fp,
            )
            if cursor_window.field_path not in extract_fields:
                extract_fields.append(cursor_window.field_path)

        snapshot: dict[str, Any] = {
            "pipelineName": pipeline.name,
            "pipelineVersion": pipeline.pipelineVersion,
            "mappingId": str(mapping.id),
            "mappingVersion": mapping.mappingVersion,
            "syncMode": pipeline.syncMode,
            "batchSize": pipeline.syncConfig.batchSize,
            "batchTimeoutSeconds": pipeline.syncConfig.batchTimeoutSeconds,
            "maxRetries": pipeline.syncConfig.maxRetries,
            "writeStrategy": pipeline.writeStrategy,
            "conflictKeyFields": list(pipeline.writeConfig.conflictKeyFields),
            "conflictBehavior": pipeline.writeConfig.conflictBehavior,
            "commitPerBatch": pipeline.writeConfig.commitPerBatch,
            "idempotencyMode": idempotency.strategy,
            "replaySafe": idempotency.replay_safe,
            "sourceConnectorType": src_conn.connector_type,
            "sourceConnectionName": src_conn.name,
            "sourceObjectKey": pipeline.sourceObjectKey,
            "sourceSchemaFingerprint": src_schema.schemaFingerprint,
            "destinationConnectorType": dst_conn.connector_type,
            "destinationConnectionName": dst_conn.name,
            "destinationObjectKey": pipeline.destinationObjectKey,
            "destinationSchemaFingerprint": dst_schema.schemaFingerprint,
            "requiredSourceFields": list(plan.required_source_fields),
            "extractSourceFields": list(extract_fields),
            "destinationColumns": list(plan.destination_columns),
            "ruleCount": len(mapping.rules),
        }
        if cursor_window is not None:
            snapshot.update(
                {
                    "cursorFieldPath": cursor_window.field_path,
                    "cursorStrategy": cursor_window.strategy,
                    "cursorCanonicalType": cursor_window.canonical_type,
                    "cursorConfigFingerprint": cursor_window.cursor_config_fingerprint,
                    "lookbackWindowSeconds": cursor_window.lookback_window_seconds,
                    "initialCursorValue": cursor_window.initial_cursor_str,
                    "cursorBefore": cursor_window.prior_committed_cursor_str,
                    "cursorFilterOperator": cursor_window.filter_operator,
                    "cursorFilterBound": cursor_window.filter_bound_str,
                    "isFirstIncrementalRun": cursor_window.is_first_run,
                }
            )
        snapshot_fp = compute_snapshot_fingerprint(snapshot)

        return _PreparedExecutionInputs(
            pipeline=pipeline,
            source_connection=src_conn,
            destination_connection=dst_conn,
            source_config=src_cfg,
            destination_config=dst_cfg,
            source_schema=src_schema,
            destination_schema=dst_schema,
            source_object=src_obj,
            destination_object=dst_obj,
            mapping=mapping,
            plan=plan,
            extract_fields=extract_fields,
            source_pk_fields=src_pks,
            destination_field_types=dst_types,
            execution_snapshot=snapshot,
            snapshot_fingerprint=snapshot_fp,
            idempotency=idempotency,
            cursor_window=cursor_window,
            expected_cursor_state_version=expected_cursor_state_version,
        )

    def _require_connector_execution_supported(
        self,
        connector_type: Any,
        *,
        role: str,
        sync_mode: str = "full",
        require_extract: bool = False,
        require_write: bool = False,
    ) -> None:
        cap = self._capability_registry.get(connector_type)
        has_runtime = (
            self._extractor_registry.get(connector_type) is not None
            if require_extract
            else self._writer_registry.get(connector_type) is not None
        )
        if (
            cap is None
            or not cap.executionImplemented
            or not has_runtime
            or (require_extract and not cap.canExtractData)
            or (require_write and not cap.canWriteData)
        ):
            raise SyncExecutionError(
                error_code="CONNECTOR_EXECUTION_UNSUPPORTED",
                message=(
                    f"{role} connector '{connector_type}' is not supported and live-verified "
                    "for pipeline execution in this release."
                ),
                phase="plan",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        if sync_mode == "incremental" and not cap.incrementalExecutionImplemented:
            raise SyncExecutionError(
                error_code="INCREMENTAL_EXECUTION_UNSUPPORTED",
                message=(
                    f"{role} connector '{connector_type}' is not live-verified for incremental "
                    "execution in this release."
                ),
                phase="plan",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

    def _normalize_runtime_config(
        self,
        record: ConnectionRecord,
        *,
        role: str,
    ) -> SqlPersistentConfig | MongoDbPersistentConfig:
        try:
            cfg = normalize_stored_config_for_read(record.connector_type, record.config)
        except ValueError as exc:
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message=f"{role} connection configuration is invalid: {exc}",
                phase="plan",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            ) from exc
        if not isinstance(cfg, (SqlPersistentConfig, MongoDbPersistentConfig)):
            raise SyncExecutionError(
                error_code="CONNECTOR_EXECUTION_UNSUPPORTED",
                message=f"{role} connector '{record.connector_type}' cannot execute data sync.",
                phase="plan",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        return cfg

    async def _load_decrypted_credentials(
        self,
        record: ConnectionRecord,
    ) -> StoredCredentialPayload | None:
        stored_cred = await self._credential_repo.get_by_connection_id(record.id)
        if stored_cred is None:
            return None
        if self._encryption_service is None:
            raise CredentialConfigurationError(
                "Credential encryption service is not configured for decryption."
            )
        return self._encryption_service.decrypt(
            connection_id=record.id,
            connector_type=record.connector_type,
            encrypted=stored_cred.encrypted,
        )

    async def _execute_run_task(
        self,
        run_id: str,
        prepared: _PreparedExecutionInputs,
        cancel_event: asyncio.Event,
        *,
        worker_claim_id: str | None = None,
        initial_checkpoints: list[SyncCheckpointResponse] | None = None,
        initial_recovery: RecoveryAssessment | None = None,
        initial_retry_attempt: int = 0,
        initial_run: SyncRunResponse | None = None,
    ) -> None:
        started_monotonic = time.monotonic()
        recovery_started_monotonic = time.monotonic() if initial_recovery is not None else None
        phase: SyncRunErrorPhase = "lifecycle"
        src_creds: StoredCredentialPayload | None = None
        dst_creds: StoredCredentialPayload | None = None
        secret_tokens: list[str] = []
        username_tokens: list[str] = []

        recorder = self._new_recorder(run_id, str(prepared.pipeline.id))
        await recorder.init_sequence_from_db()

        # Assign worker claim/lease ID cleanly for both fresh runs and recovered runs
        active_claim_id = worker_claim_id or str(uuid.uuid4())
        expected_claim_id = worker_claim_id  # Non-None for resumed recovery runs
        lease_lost_event = asyncio.Event()
        stop_lease_renewal = asyncio.Event()
        lease_renewal_task: asyncio.Task[None] | None = None

        async def _lease_renewal_loop() -> None:
            while not stop_lease_renewal.is_set():
                try:
                    await asyncio.wait_for(
                        stop_lease_renewal.wait(),
                        timeout=self._lease_renewal_interval_seconds,
                    )
                    return
                except TimeoutError:
                    try:
                        still_owned = await self._sync_run_repo.renew_execution_lease(
                            run_id,
                            claim_id=active_claim_id,
                            lease_seconds=self._active_lease_seconds,
                        )
                    except Exception:
                        still_owned = False
                    if not still_owned:
                        lease_lost_event.set()
                        return

        extract_ms_accum = float(initial_run.extractDurationMs or 0) if initial_run else 0.0
        transform_ms_accum = float(initial_run.transformDurationMs or 0) if initial_run else 0.0
        write_ms_accum = float(initial_run.writeDurationMs or 0) if initial_run else 0.0
        backoff_ms_accum = float(initial_run.retryBackoffDurationMs or 0) if initial_run else 0.0
        prior_recovery_ms = float(initial_run.recoveryDurationMs or 0) if initial_run else 0.0
        attempted_batches = initial_run.attemptedBatches if initial_run else 0
        retried_batches = initial_run.retriedBatches if initial_run else 0
        replayed_batches = initial_run.replayedBatches if initial_run else 0

        rows_extracted = (
            initial_recovery.reconstructed_counters.rowsExtracted if initial_recovery else 0
        )
        rows_transformed = (
            initial_recovery.reconstructed_counters.rowsTransformed if initial_recovery else 0
        )
        committed_inserted = (
            initial_recovery.reconstructed_counters.rowsInserted if initial_recovery else 0
        )
        committed_updated = (
            initial_recovery.reconstructed_counters.rowsUpdated if initial_recovery else 0
        )
        committed_skipped = (
            initial_recovery.reconstructed_counters.rowsSkipped if initial_recovery else 0
        )
        batches_completed = (
            initial_recovery.reconstructed_counters.batchesCompleted if initial_recovery else 0
        )
        seq_no = initial_recovery.next_sequence_no if initial_recovery else 1
        existing_by_seq: dict[int, SyncCheckpointResponse] = {
            cp.sequenceNo: cp for cp in (initial_checkpoints or [])
        }

        cursor_window = prepared.cursor_window
        prior_cursor_str = (
            cursor_window.prior_committed_cursor_str if cursor_window is not None else None
        )
        observed_max_cursor: CursorScalarValue | None = (
            initial_recovery.committed_max_cursor if initial_recovery else None
        )

        # Hydrate keyset continuation boundary from last committed checkpoint (if any)
        src_fields_by_path = {f.fieldPath: f for f in prepared.source_object.fields}
        resume_fields: list[str] | None = None
        resume_values: list[Any] | None = None
        if initial_recovery and initial_recovery.resume_boundary:
            parsed_rk = parse_resume_keyset_values(
                boundary=initial_recovery.resume_boundary,
                source_fields_by_path=src_fields_by_path,
            )
            if parsed_rk is not None:
                resume_fields, resume_values = parsed_rk

        # Non-transactional connectors (MongoDB) always commit per batch
        dst_cap = self._capability_registry.get(prepared.destination_connection.connector_type)
        commit_per_batch = bool(
            prepared.pipeline.writeConfig.commitPerBatch
            or not (dst_cap and dst_cap.supportsTransactionalWrites)
        )

        retry_policy = RetryPolicy(
            max_retries=prepared.pipeline.syncConfig.maxRetries,
            base_delay_seconds=self._default_retry_policy.base_delay_seconds,
            multiplier=self._default_retry_policy.multiplier,
            max_delay_seconds=self._default_retry_policy.max_delay_seconds,
            jitter_ratio=self._default_retry_policy.jitter_ratio,
        )
        retry_attempt = initial_retry_attempt

        def _current_counters(rows_failed: int = 0) -> SyncRunCounters:
            return SyncRunCounters(
                rowsExtracted=rows_extracted,
                rowsTransformed=rows_transformed,
                rowsInserted=committed_inserted,
                rowsUpdated=committed_updated,
                rowsSkipped=committed_skipped,
                rowsFailed=rows_failed,
                batchesCompleted=batches_completed,
            )

        def _current_metrics_patch() -> dict[str, int | None]:
            rec_ms: int | None = None
            if recovery_started_monotonic is not None:
                rec_ms = max(
                    0,
                    int(prior_recovery_ms + (time.monotonic() - recovery_started_monotonic) * 1000),
                )
            elif prior_recovery_ms > 0:
                rec_ms = int(prior_recovery_ms)
            return {
                "extractDurationMs": max(0, int(extract_ms_accum)),
                "transformDurationMs": max(0, int(transform_ms_accum)),
                "writeDurationMs": max(0, int(write_ms_accum)),
                "retryBackoffDurationMs": (
                    max(0, int(backoff_ms_accum))
                    if (backoff_ms_accum > 0 or retry_attempt > 0)
                    else None
                ),
                "recoveryDurationMs": rec_ms,
                "attemptedBatches": attempted_batches,
                "retriedBatches": retried_batches,
                "replayedBatches": replayed_batches,
            }

        try:
            src_creds = await self._load_decrypted_credentials(prepared.source_connection)
            dst_creds = await self._load_decrypted_credentials(prepared.destination_connection)

            src_legacy_user = _extract_legacy_username(prepared.source_connection)
            dst_legacy_user = _extract_legacy_username(prepared.destination_connection)

            src_secrets, src_users = _collect_secret_tokens(
                src_creds,
                legacy_username=src_legacy_user,
            )
            dst_secrets, dst_users = _collect_secret_tokens(
                dst_creds,
                legacy_username=dst_legacy_user,
            )
            secret_tokens = [*src_secrets, *dst_secrets]
            username_tokens = [*src_users, *dst_users]
            recorder.update_secrets(tuple(secret_tokens), tuple(username_tokens))

            extractor = self._extractor_registry.get(prepared.source_connection.connector_type)
            writer = self._writer_registry.get(prepared.destination_connection.connector_type)
            if extractor is None or writer is None:
                raise SyncExecutionError(
                    error_code="CONNECTOR_EXECUTION_UNSUPPORTED",
                    message="Source extractor or destination writer runtime is not registered.",
                    phase="plan",
                )

            batch_timeout = prepared.pipeline.syncConfig.batchTimeoutSeconds

            while True:
                if cancel_event.is_set():
                    raise _RunCancelledSignal()

                try:
                    running_row = await self._sync_run_repo.mark_running(
                        run_id,
                        claim_id=active_claim_id,
                        expected_claim_id=expected_claim_id,
                        lease_seconds=self._active_lease_seconds,
                    )
                except DatabaseConflictError as conf_exc:
                    if getattr(conf_exc, "error_code", "") == "STALE_RECOVERY_CLAIM":
                        raise _StaleWorkerLeaseSignal() from conf_exc
                    raise
                if running_row is None:
                    # Cancelled before execution or claim lost cleanly
                    return
                expected_claim_id = active_claim_id
                if lease_renewal_task is None:
                    lease_renewal_task = asyncio.create_task(
                        _lease_renewal_loop(),
                        name=f"sync-lease-{run_id}",
                    )

                if retry_attempt == 0 and initial_recovery is None:
                    await recorder.record(
                        severity="INFO",
                        event_code=EVENT_RUN_STARTED,
                        phase="lifecycle",
                        message=(
                            f"Execution started ({prepared.source_connection.connector_type} -> "
                            f"{prepared.destination_connection.connector_type})."
                        ),
                        context={
                            "sourceObject": prepared.pipeline.sourceObjectKey,
                            "destinationObject": prepared.pipeline.destinationObjectKey,
                            "commitPerBatch": commit_per_batch,
                        },
                        flush_now=True,
                    )
                elif retry_attempt > 0:
                    await recorder.record(
                        severity="INFO",
                        event_code=EVENT_RETRY_RESUMED,
                        phase="retry",
                        message=(
                            f"Starting retry attempt {retry_attempt}/{retry_policy.max_retries}."
                        ),
                        context={"retryAttempt": retry_attempt, "nextSequenceNo": seq_no},
                    )

                # Track uncommitted batches strictly for the current attempt
                attempt_batch_len = 0
                current_batch_ref: list[dict[str, Any]] | None = None
                current_cp: SyncCheckpointResponse | None = None
                write_in_flight = False
                deferred_tx_cps: list[
                    tuple[SyncCheckpointResponse, int, int, int, int, int, CursorScalarValue | None]
                ] = []

                extractor_ctx = ExtractorContext(
                    run_id=run_id,
                    connector_type=prepared.source_connection.connector_type,
                    config=prepared.source_config,
                    credentials=src_creds,
                    legacy_username=src_legacy_user,
                    object_key=prepared.pipeline.sourceObjectKey,
                    source_fields=prepared.extract_fields,
                    primary_key_fields=prepared.source_pk_fields,
                    batch_size=prepared.pipeline.syncConfig.batchSize,
                    timeout_seconds=batch_timeout,
                    cancel_event=cancel_event,
                    cursor_field_path=(
                        cursor_window.field_path if cursor_window is not None else None
                    ),
                    cursor_operator=(
                        cursor_window.filter_operator if cursor_window is not None else None
                    ),
                    cursor_filter_bound=(
                        cursor_window.filter_bound if cursor_window is not None else None
                    ),
                    resume_keyset_fields=resume_fields,
                    resume_keyset_values=resume_values,
                )
                writer_ctx = WriterContext(
                    run_id=run_id,
                    connector_type=prepared.destination_connection.connector_type,
                    config=prepared.destination_config,
                    credentials=dst_creds,
                    legacy_username=dst_legacy_user,
                    object_key=prepared.pipeline.destinationObjectKey,
                    destination_columns=prepared.plan.destination_columns,
                    destination_field_types=prepared.destination_field_types,
                    write_strategy=prepared.pipeline.writeStrategy,
                    conflict_key_fields=list(prepared.pipeline.writeConfig.conflictKeyFields),
                    conflict_behavior=prepared.pipeline.writeConfig.conflictBehavior,
                    commit_per_batch=prepared.pipeline.writeConfig.commitPerBatch,
                    timeout_seconds=batch_timeout,
                )

                try:
                    async with writer.open_session(writer_ctx) as write_session:
                        phase = "extract"
                        extract_wait_start = time.monotonic()
                        async for batch in extractor.extract_batches(extractor_ctx):
                            extract_ms_accum += max(
                                0.0, (time.monotonic() - extract_wait_start) * 1000
                            )
                            attempted_batches += 1
                            if retry_attempt > 0:
                                retried_batches += 1
                            attempt_batch_len = len(batch)
                            current_batch_ref = batch

                            if cancel_event.is_set():
                                raise _RunCancelledSignal()

                            await recorder.record(
                                severity="DEBUG",
                                event_code=EVENT_EXTRACTION_COMPLETED,
                                phase="extract",
                                message=f"Extracted batch #{seq_no} ({len(batch)} rows).",
                                context={"sequenceNo": seq_no, "rows": len(batch)},
                            )

                            batch_max_cursor: CursorScalarValue | None = None
                            if cursor_window is not None:
                                for row in batch:
                                    raw_cur = read_row_cursor_value(row, cursor_window.field_path)
                                    parsed_cur = parse_cursor_scalar(
                                        raw_cur,
                                        strategy=cursor_window.strategy,
                                        canonical_type=cursor_window.canonical_type,
                                        phase="extract",
                                    )
                                    if (
                                        batch_max_cursor is None
                                        or compare_cursor_values(parsed_cur, batch_max_cursor) > 0
                                    ):
                                        batch_max_cursor = parsed_cur

                            boundary = build_batch_source_boundary(
                                sync_mode=prepared.pipeline.syncMode,
                                connector_type=prepared.source_connection.connector_type,
                                batch=batch,
                                source_pk_fields=prepared.source_pk_fields,
                                cursor_field_path=(
                                    cursor_window.field_path if cursor_window is not None else None
                                ),
                                cursor_strategy=(
                                    cursor_window.strategy if cursor_window is not None else None
                                ),
                                cursor_canonical_type=(
                                    cursor_window.canonical_type
                                    if cursor_window is not None
                                    else None
                                ),
                            )

                            phase = "transform"
                            tf_start = time.monotonic()
                            transformed = prepared.plan.transform_batch(batch)
                            transform_ms_accum += max(0.0, (time.monotonic() - tf_start) * 1000)
                            await recorder.record(
                                severity="DEBUG",
                                event_code=EVENT_TRANSFORMATION_COMPLETED,
                                phase="transform",
                                message=(
                                    f"Transformed batch #{seq_no} ({len(transformed)} output rows)."
                                ),
                                context={"sequenceNo": seq_no, "rows": len(transformed)},
                            )

                            if cancel_event.is_set():
                                raise _RunCancelledSignal()

                            # Persist checkpoint INTENT strictly before destination write
                            if self._checkpoint_repo is not None:
                                existing_cp = existing_by_seq.get(seq_no)
                                if existing_cp is not None and existing_cp.checkpointState in (
                                    "pending",
                                    "retry_pending",
                                    "ambiguous",
                                ):
                                    replayed_batches += 1
                                    current_cp = await self._checkpoint_repo.reopen_for_replay(
                                        str(existing_cp.id),
                                        rows_extracted=len(batch),
                                        rows_transformed=len(transformed),
                                        recovery_metadata={
                                            "attempt": retry_attempt,
                                            "commitPerBatch": commit_per_batch,
                                        },
                                        expected_claim_id=expected_claim_id,
                                    )
                                    if current_cp is not None:
                                        existing_by_seq[seq_no] = current_cp
                                else:
                                    idem_key = compute_checkpoint_idempotency_key(
                                        run_id=run_id,
                                        sequence_no=seq_no,
                                        snapshot_fingerprint=prepared.snapshot_fingerprint,
                                        source_boundary=boundary,
                                    )
                                    current_cp = await self._checkpoint_repo.insert_checkpoint(
                                        run_id=run_id,
                                        pipeline_id=str(prepared.pipeline.id),
                                        sequence_no=seq_no,
                                        idempotency_key=idem_key,
                                        checkpoint_state="processing",
                                        source_boundary=boundary,
                                        snapshot_fingerprint=prepared.snapshot_fingerprint,
                                        rows_extracted=len(batch),
                                        rows_transformed=len(transformed),
                                        write_outcome="in_flight",
                                        idempotency_strategy=prepared.idempotency.strategy,
                                        recovery_metadata={
                                            "attempt": retry_attempt,
                                            "commitPerBatch": commit_per_batch,
                                            **(
                                                {"singleTransactionDeferred": True}
                                                if not commit_per_batch
                                                else {}
                                            ),
                                        },
                                        expected_claim_id=expected_claim_id,
                                    )
                                    existing_by_seq[seq_no] = current_cp

                            if lease_lost_event.is_set() or not (
                                await self._sync_run_repo.renew_execution_lease(
                                    run_id,
                                    claim_id=active_claim_id,
                                    lease_seconds=self._active_lease_seconds,
                                )
                            ):
                                lease_lost_event.set()
                                raise _StaleWorkerLeaseSignal()

                            phase = "write"
                            wr_start = time.monotonic()
                            write_in_flight = True
                            async with asyncio.timeout(batch_timeout):
                                write_res = await write_session.write_batch(transformed)
                            write_in_flight = False
                            write_ms_accum += max(0.0, (time.monotonic() - wr_start) * 1000)

                            await recorder.record(
                                severity="INFO",
                                event_code=EVENT_BATCH_WRITTEN,
                                phase="write",
                                message=(
                                    f"Wrote batch #{seq_no}: +{write_res.inserted} inserted, "
                                    f"{write_res.updated} updated, {write_res.skipped} skipped."
                                ),
                                context={
                                    "sequenceNo": seq_no,
                                    "inserted": write_res.inserted,
                                    "updated": write_res.updated,
                                    "skipped": write_res.skipped,
                                },
                            )

                            if commit_per_batch:
                                if self._checkpoint_repo is not None and current_cp is not None:
                                    committed_cp = await self._checkpoint_repo.mark_committed(
                                        str(current_cp.id),
                                        rows_inserted=write_res.inserted,
                                        rows_updated=write_res.updated,
                                        rows_skipped=write_res.skipped,
                                        expected_claim_id=expected_claim_id,
                                    )
                                    if committed_cp is not None:
                                        existing_by_seq[seq_no] = committed_cp

                                await recorder.record(
                                    severity="INFO",
                                    event_code=EVENT_CHECKPOINT_COMMITTED,
                                    phase="checkpoint",
                                    message=f"Committed checkpoint #{seq_no}.",
                                    context={
                                        "sequenceNo": seq_no,
                                        "boundaryKind": boundary.get("boundaryKind"),
                                    },
                                )

                                rows_extracted += len(batch)
                                rows_transformed += len(transformed)
                                committed_inserted += write_res.inserted
                                committed_updated += write_res.updated
                                committed_skipped += write_res.skipped
                                batches_completed += 1
                                if batch_max_cursor is not None and (
                                    observed_max_cursor is None
                                    or compare_cursor_values(batch_max_cursor, observed_max_cursor)
                                    > 0
                                ):
                                    observed_max_cursor = batch_max_cursor

                                parsed_rk = parse_resume_keyset_values(
                                    boundary=boundary,
                                    source_fields_by_path=src_fields_by_path,
                                )
                                if parsed_rk is not None:
                                    resume_fields, resume_values = parsed_rk

                                await self._sync_run_repo.update_progress(
                                    run_id,
                                    _current_counters(),
                                    expected_claim_id=expected_claim_id,
                                    lease_seconds=self._active_lease_seconds,
                                    metrics_patch=_current_metrics_patch(),
                                )
                            else:
                                # Single-TX mode: defer commit until TX context exits
                                assert current_cp is not None or self._checkpoint_repo is None
                                if current_cp is not None:
                                    deferred_tx_cps.append(
                                        (
                                            current_cp,
                                            len(batch),
                                            len(transformed),
                                            write_res.inserted,
                                            write_res.updated,
                                            write_res.skipped,
                                            batch_max_cursor,
                                        )
                                    )

                            current_cp = None
                            current_batch_ref = None
                            attempt_batch_len = 0
                            seq_no += 1

                            if cancel_event.is_set():
                                raise _RunCancelledSignal()
                            phase = "extract"
                            extract_wait_start = time.monotonic()

                        # Record elapsed extract wait after final iterator exhaustion
                        extract_ms_accum += max(0.0, (time.monotonic() - extract_wait_start) * 1000)

                        # Confirm single-TX lease ownership before committing destination TX
                        if not commit_per_batch and deferred_tx_cps:
                            if lease_lost_event.is_set() or not (
                                await self._sync_run_repo.renew_execution_lease(
                                    run_id,
                                    claim_id=active_claim_id,
                                    lease_seconds=self._active_lease_seconds,
                                )
                            ):
                                lease_lost_event.set()
                                raise _StaleWorkerLeaseSignal()

                    # Session context exited cleanly -> single-TX PG destination committed
                    if not commit_per_batch and deferred_tx_cps:
                        for (
                            d_cp,
                            d_ext,
                            d_tf,
                            d_ins,
                            d_upd,
                            d_skip,
                            d_max_c,
                        ) in deferred_tx_cps:
                            if self._checkpoint_repo is not None:
                                committed_cp = await self._checkpoint_repo.mark_committed(
                                    str(d_cp.id),
                                    rows_inserted=d_ins,
                                    rows_updated=d_upd,
                                    rows_skipped=d_skip,
                                    recovery_metadata={"singleTransactionCommitted": True},
                                    expected_claim_id=expected_claim_id,
                                )
                                if committed_cp is not None:
                                    existing_by_seq[d_cp.sequenceNo] = committed_cp
                            rows_extracted += d_ext
                            rows_transformed += d_tf
                            committed_inserted += d_ins
                            committed_updated += d_upd
                            committed_skipped += d_skip
                            batches_completed += 1
                            if d_max_c is not None and (
                                observed_max_cursor is None
                                or compare_cursor_values(d_max_c, observed_max_cursor) > 0
                            ):
                                observed_max_cursor = d_max_c
                        await recorder.record(
                            severity="INFO",
                            event_code=EVENT_SINGLE_TX_COMMITTED,
                            phase="checkpoint",
                            message=(
                                f"Committed {len(deferred_tx_cps)} deferred single-transaction "
                                "checkpoint(s)."
                            ),
                            context={"checkpoints": len(deferred_tx_cps)},
                        )
                        deferred_tx_cps.clear()

                    # Attempt succeeded completely! Exit retry loop and finalize.
                    break

                except (_RunCancelledSignal, _StaleWorkerLeaseSignal):
                    raise
                except Exception as exc:
                    write_was_in_flight = write_in_flight
                    write_in_flight = False

                    if isinstance(exc, DatabaseConflictError) and (
                        getattr(exc, "error_code", "") == "STALE_RECOVERY_CLAIM"
                    ):
                        raise _StaleWorkerLeaseSignal() from exc

                    classification = classify_execution_failure(
                        exc,
                        phase=phase,
                        write_in_flight=write_was_in_flight,
                        connector_type=prepared.destination_connection.connector_type,
                        commit_per_batch=commit_per_batch,
                    )
                    if classification.category == "cancelled":
                        raise _RunCancelledSignal() from exc

                    safe_msg = sanitize_error_message(
                        classification.message,
                        "Pipeline execution failed.",
                        known_secrets=tuple(secret_tokens),
                        known_usernames=tuple(username_tokens),
                    )

                    # Cleanly mark any rolled-back single-tx checkpoints
                    if not commit_per_batch and deferred_tx_cps and self._checkpoint_repo:
                        for d_cp, *_rest in deferred_tx_cps:
                            upd_d = await self._checkpoint_repo.mark_state(
                                str(d_cp.id),
                                checkpoint_state=(
                                    "retry_pending"
                                    if (
                                        classification.category == "retryable"
                                        and retry_attempt < retry_policy.max_retries
                                    )
                                    else "failed"
                                ),
                                write_outcome="rolled_back",
                                error_code=classification.error_code[:64],
                                error_message=safe_msg[:500],
                            )
                            if upd_d is not None:
                                existing_by_seq[d_cp.sequenceNo] = upd_d
                        deferred_tx_cps.clear()

                    # Persist failure/ambiguity on checkpoint (or create one on transform error)
                    if self._checkpoint_repo is not None:
                        if current_cp is None and current_batch_ref is not None:
                            err_boundary = build_batch_source_boundary(
                                sync_mode=prepared.pipeline.syncMode,
                                connector_type=prepared.source_connection.connector_type,
                                batch=current_batch_ref,
                                source_pk_fields=prepared.source_pk_fields,
                                cursor_field_path=(
                                    cursor_window.field_path if cursor_window is not None else None
                                ),
                                cursor_strategy=(
                                    cursor_window.strategy if cursor_window is not None else None
                                ),
                                cursor_canonical_type=(
                                    cursor_window.canonical_type
                                    if cursor_window is not None
                                    else None
                                ),
                            )
                            idem_key = compute_checkpoint_idempotency_key(
                                run_id=run_id,
                                sequence_no=seq_no,
                                snapshot_fingerprint=prepared.snapshot_fingerprint,
                                source_boundary=err_boundary,
                            )
                            existing_err_cp = existing_by_seq.get(seq_no)
                            if existing_err_cp is None:
                                cp_state = (
                                    "retry_pending"
                                    if (
                                        classification.category == "retryable"
                                        and retry_attempt < retry_policy.max_retries
                                    )
                                    else "failed"
                                )
                                created_err = await self._checkpoint_repo.insert_checkpoint(
                                    run_id=run_id,
                                    pipeline_id=str(prepared.pipeline.id),
                                    sequence_no=seq_no,
                                    idempotency_key=idem_key,
                                    checkpoint_state=cp_state,
                                    source_boundary=err_boundary,
                                    snapshot_fingerprint=prepared.snapshot_fingerprint,
                                    rows_extracted=len(current_batch_ref),
                                    rows_transformed=0,
                                    write_outcome="not_started",
                                    idempotency_strategy=prepared.idempotency.strategy,
                                    recovery_metadata={"attempt": retry_attempt},
                                )
                                current_cp = await self._checkpoint_repo.mark_state(
                                    str(created_err.id),
                                    checkpoint_state=cp_state,
                                    write_outcome="not_started",
                                    rows_failed=len(current_batch_ref),
                                    error_code=classification.error_code[:64],
                                    error_message=safe_msg[:500],
                                )
                                if current_cp is not None:
                                    existing_by_seq[seq_no] = current_cp
                            else:
                                current_cp = existing_err_cp
                        elif current_cp is not None:
                            target_state = (
                                "ambiguous"
                                if classification.is_ambiguous
                                else (
                                    "retry_pending"
                                    if (
                                        classification.category == "retryable"
                                        and retry_attempt < retry_policy.max_retries
                                    )
                                    else "failed"
                                )
                            )
                            target_outcome = (
                                "ambiguous"
                                if classification.is_ambiguous
                                else ("rolled_back" if write_was_in_flight else "failed")
                            )
                            updated_cp = await self._checkpoint_repo.mark_state(
                                str(current_cp.id),
                                checkpoint_state=target_state,  # type: ignore[arg-type]
                                write_outcome=target_outcome,  # type: ignore[arg-type]
                                rows_failed=attempt_batch_len,
                                error_code=classification.error_code[:64],
                                error_message=safe_msg[:500],
                            )
                            if updated_cp is not None:
                                existing_by_seq[seq_no] = updated_cp

                    # Decide retry vs intervention_required vs terminal failed
                    can_auto_retry = retry_attempt < retry_policy.max_retries and (
                        classification.category == "retryable"
                        or (classification.is_ambiguous and prepared.idempotency.replay_safe)
                    )
                    if can_auto_retry:
                        retry_attempt += 1
                        delay_sec = compute_retry_delay_seconds(retry_attempt, retry_policy)
                        next_retry_at = datetime.now(UTC) + timedelta(seconds=delay_sec)
                        await self._sync_run_repo.mark_retrying(
                            run_id,
                            retry_attempt=retry_attempt,
                            next_retry_at=next_retry_at,
                            error=SyncRunErrorInfo(
                                code=classification.error_code[:64],
                                message=safe_msg[:500],
                                phase=classification.phase,
                            ),
                            counters=_current_counters(),
                            expected_claim_id=expected_claim_id,
                            lease_seconds=self._active_lease_seconds,
                            metrics_patch=_current_metrics_patch(),
                        )
                        logger.info(
                            "Scheduling retry %d/%d for run_id=%s in %.2fs (%s)",
                            retry_attempt,
                            retry_policy.max_retries,
                            run_id,
                            delay_sec,
                            classification.error_code,
                        )
                        await recorder.record(
                            severity="WARNING",
                            event_code=EVENT_RETRY_SCHEDULED,
                            phase="retry",
                            message=(
                                f"Transient {classification.phase} failure "
                                f"({classification.error_code}); scheduling retry "
                                f"{retry_attempt}/{retry_policy.max_retries} in {delay_sec:.2f}s."
                            ),
                            context={
                                "retryAttempt": retry_attempt,
                                "maxRetries": retry_policy.max_retries,
                                "delaySeconds": round(delay_sec, 3),
                                "errorCode": classification.error_code,
                                "sequenceNo": seq_no,
                            },
                            flush_now=True,
                        )
                        backoff_start = time.monotonic()
                        still_active = await sleep_with_cancellation(delay_sec, cancel_event)
                        backoff_ms_accum += max(0.0, (time.monotonic() - backoff_start) * 1000)
                        if not still_active:
                            raise _RunCancelledSignal() from exc
                        continue

                    if classification.is_ambiguous:
                        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
                        reason_text = (
                            f"Batch #{seq_no} destination write outcome is ambiguous under "
                            f"'{prepared.idempotency.strategy}'. "
                            + (
                                "Idempotent replay is safe via recovery."
                                if prepared.idempotency.replay_safe
                                else (
                                    "Manual inspection is required because write strategy "
                                    "is not idempotent."
                                )
                            )
                        )
                        await recorder.record(
                            severity="WARNING",
                            event_code=EVENT_INTERVENTION_REQUIRED,
                            phase="write",
                            message=reason_text,
                            context={
                                "sequenceNo": seq_no,
                                "errorCode": "AMBIGUOUS_WRITE_OUTCOME",
                                "replaySafe": prepared.idempotency.replay_safe,
                            },
                            flush_now=True,
                        )
                        await self._sync_run_repo.mark_intervention_required(
                            run_id,
                            counters=_current_counters(rows_failed=attempt_batch_len),
                            duration_ms=duration_ms,
                            error=SyncRunErrorInfo(
                                code="AMBIGUOUS_WRITE_OUTCOME",
                                message=safe_msg[:500],
                                phase="write",
                            ),
                            intervention_reason=reason_text,
                            expected_claim_id=expected_claim_id,
                            metrics_patch=_current_metrics_patch(),
                        )
                        logger.warning(
                            "Run requires intervention (ambiguous write): run_id=%s seq=%d",
                            run_id,
                            seq_no,
                        )
                        return

                    # Non-retryable or retries exhausted -> terminal failure
                    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
                    failed_rows = (
                        attempt_batch_len if classification.phase in ("transform", "write") else 0
                    )
                    await recorder.record(
                        severity="ERROR",
                        event_code=EVENT_RUN_FAILED,
                        phase=classification.phase,
                        message=f"{classification.error_code}: {safe_msg}",
                        context={
                            "errorCode": classification.error_code,
                            "phase": classification.phase,
                            "rowsFailed": failed_rows,
                        },
                        flush_now=True,
                    )
                    await self._sync_run_repo.finalize_run(
                        run_id,
                        status="failed",
                        counters=_current_counters(rows_failed=failed_rows),
                        duration_ms=duration_ms,
                        error=SyncRunErrorInfo(
                            code=classification.error_code[:64],
                            message=safe_msg[:500],
                            phase=classification.phase,
                        ),
                        cursor_after=prior_cursor_str,
                        cursor_advanced=False,
                        expected_claim_id=expected_claim_id,
                        metrics_patch=_current_metrics_patch(),
                    )
                    return

            if cancel_event.is_set():
                raise _RunCancelledSignal()

            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            metrics_patch = _current_metrics_patch()
            if cursor_window is None:
                await recorder.record(
                    severity="INFO",
                    event_code=EVENT_RUN_COMPLETED,
                    phase="lifecycle",
                    message=(
                        f"Completed {prepared.pipeline.syncMode} sync run: "
                        f"{rows_extracted} extracted, {committed_inserted} inserted, "
                        f"{committed_updated} updated."
                    ),
                    context={
                        "durationMs": duration_ms,
                        "batchesCompleted": batches_completed,
                    },
                    flush_now=True,
                )
                await self._sync_run_repo.finalize_run(
                    run_id,
                    status="completed",
                    counters=_current_counters(),
                    duration_ms=duration_ms,
                    error=None,
                    cursor_after=None,
                    cursor_advanced=False,
                    expected_claim_id=expected_claim_id,
                    metrics_patch=metrics_patch,
                )
            else:
                phase = "lifecycle"
                next_cursor_str, cursor_advanced = compute_next_committed_cursor(
                    prior_val=cursor_window.prior_committed_cursor,
                    observed_max_val=observed_max_cursor,
                    canonical_type=cursor_window.canonical_type,
                )
                try:
                    await self._commit_incremental_completion(
                        run_id=run_id,
                        pipeline=prepared.pipeline,
                        cursor_window=cursor_window,
                        next_cursor_str=next_cursor_str,
                        cursor_advanced=cursor_advanced,
                        expected_state_version=prepared.expected_cursor_state_version,
                        expected_claim_id=expected_claim_id,
                        counters=_current_counters(),
                        duration_ms=duration_ms,
                        metrics_patch=metrics_patch,
                    )
                    if cursor_advanced and next_cursor_str is not None:
                        await recorder.record(
                            severity="INFO",
                            event_code=EVENT_CURSOR_COMMITTED,
                            phase="cursor",
                            message=(
                                f"Advanced incremental cursor '{cursor_window.field_path}' "
                                f"to {next_cursor_str}."
                            ),
                            context={
                                "cursorField": cursor_window.field_path,
                                "cursorAfter": next_cursor_str,
                            },
                        )
                    await recorder.record(
                        severity="INFO",
                        event_code=EVENT_RUN_COMPLETED,
                        phase="lifecycle",
                        message=(
                            f"Completed incremental sync run: {rows_extracted} extracted, "
                            f"{committed_inserted} inserted, {committed_updated} updated."
                        ),
                        context={
                            "durationMs": duration_ms,
                            "batchesCompleted": batches_completed,
                            "cursorAdvanced": cursor_advanced,
                        },
                        flush_now=True,
                    )
                except DatabaseError as db_exc:
                    err_code = getattr(db_exc, "error_code", "CURSOR_COMMIT_FAILED")
                    if err_code == "STALE_RECOVERY_CLAIM":
                        raise _StaleWorkerLeaseSignal() from db_exc
                    await recorder.record(
                        severity="ERROR",
                        event_code=EVENT_RUN_FAILED,
                        phase="cursor",
                        message=f"Incremental cursor commit failed ({err_code}).",
                        context={"errorCode": str(err_code)},
                        flush_now=True,
                    )
                    await self._sync_run_repo.finalize_run(
                        run_id,
                        status="failed",
                        counters=_current_counters(),
                        duration_ms=duration_ms,
                        error=SyncRunErrorInfo(
                            code=str(err_code)[:64],
                            message=(
                                str(db_exc)
                                or "Failed to commit incremental cursor state atomically."
                            )[:500],
                            phase="lifecycle",
                        ),
                        cursor_after=prior_cursor_str,
                        cursor_advanced=False,
                        expected_claim_id=expected_claim_id,
                        metrics_patch=metrics_patch,
                    )
                    return
            logger.info(
                "Sync run completed: run_id=%s mode=%s pipeline_id=%s extracted=%d inserted=%d "
                "updated=%d",
                run_id,
                prepared.pipeline.syncMode,
                prepared.pipeline.id,
                rows_extracted,
                committed_inserted,
                committed_updated,
            )
        except _StaleWorkerLeaseSignal:
            logger.warning(
                "Abandoning stale worker execution for run_id=%s (superseded lease).", run_id
            )
        except _RunCancelledSignal:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            await recorder.record(
                severity="WARNING",
                event_code=EVENT_RUN_CANCELLED,
                phase="lifecycle",
                message="Sync run stopped cleanly after cooperative cancellation.",
                context={"durationMs": duration_ms, "batchesCompleted": batches_completed},
                flush_now=True,
            )
            await self._sync_run_repo.finalize_run(
                run_id,
                status="cancelled",
                counters=_current_counters(),
                duration_ms=duration_ms,
                error=None,
                cursor_after=prior_cursor_str,
                cursor_advanced=False,
                expected_claim_id=expected_claim_id,
                metrics_patch=_current_metrics_patch(),
            )
            logger.info("Sync run cancelled: run_id=%s", run_id)
        except (CredentialDecryptionError, CredentialConfigurationError):
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            await recorder.record(
                severity="ERROR",
                event_code=EVENT_RUN_FAILED,
                phase="lifecycle",
                message="Unable to decrypt connection credentials for pipeline execution.",
                context={"errorCode": "CREDENTIAL_DECRYPTION_FAILED"},
                flush_now=True,
            )
            await self._sync_run_repo.finalize_run(
                run_id,
                status="failed",
                counters=_current_counters(),
                duration_ms=duration_ms,
                error=SyncRunErrorInfo(
                    code="CREDENTIAL_DECRYPTION_FAILED",
                    message="Unable to decrypt connection credentials for pipeline execution.",
                    phase="lifecycle",
                ),
                cursor_after=prior_cursor_str,
                cursor_advanced=False,
                expected_claim_id=expected_claim_id,
                metrics_patch=_current_metrics_patch(),
            )
        except asyncio.CancelledError:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            try:
                await asyncio.shield(recorder.flush())
                await asyncio.shield(
                    self._sync_run_repo.finalize_run(
                        run_id,
                        status="cancelled",
                        counters=_current_counters(),
                        duration_ms=duration_ms,
                        error=None,
                        cursor_after=prior_cursor_str,
                        cursor_advanced=False,
                        expected_claim_id=expected_claim_id,
                        metrics_patch=_current_metrics_patch(),
                    )
                )
            except Exception as fin_exc:
                logger.debug("Cancelled run finalize failed: %s", type(fin_exc).__name__)
        except Exception as exc:
            if isinstance(exc, DatabaseConflictError) and (
                getattr(exc, "error_code", "") == "STALE_RECOVERY_CLAIM"
            ):
                logger.warning(
                    "Abandoning stale worker execution for run_id=%s (superseded lease).",
                    run_id,
                )
                return
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            safe_msg = sanitize_error_message(
                str(exc),
                "An unexpected error occurred during pipeline execution.",
                known_secrets=tuple(secret_tokens),
                known_usernames=tuple(username_tokens),
            )
            logger.warning(
                "Sync run failed unexpectedly: run_id=%s phase=%s exc=%s",
                run_id,
                phase,
                type(exc).__name__,
            )
            await recorder.record(
                severity="ERROR",
                event_code=EVENT_RUN_FAILED,
                phase=phase,
                message=safe_msg,
                context={"errorCode": "EXECUTION_FAILED", "phase": phase},
                flush_now=True,
            )
            await self._sync_run_repo.finalize_run(
                run_id,
                status="failed",
                counters=_current_counters(),
                duration_ms=duration_ms,
                error=SyncRunErrorInfo(
                    code="EXECUTION_FAILED",
                    message=safe_msg[:500],
                    phase=phase,
                ),
                cursor_after=prior_cursor_str,
                cursor_advanced=False,
                expected_claim_id=expected_claim_id,
                metrics_patch=_current_metrics_patch(),
            )
        finally:
            stop_lease_renewal.set()
            if lease_renewal_task is not None:
                lease_renewal_task.cancel()
                await asyncio.gather(lease_renewal_task, return_exceptions=True)
            await recorder.flush()
            src_creds = None
            dst_creds = None
            secret_tokens.clear()
            username_tokens.clear()
            self._active_cancel_events.pop(run_id, None)
            self._active_tasks.pop(run_id, None)

    async def _commit_incremental_completion(
        self,
        *,
        run_id: str,
        pipeline: PipelineResponse,
        cursor_window: IncrementalCursorWindow,
        next_cursor_str: str | None,
        cursor_advanced: bool,
        expected_state_version: int | None,
        expected_claim_id: str | None,
        counters: SyncRunCounters,
        duration_ms: int,
        metrics_patch: dict[str, int | None] | None = None,
    ) -> None:
        """Persist cursor advance and completed status atomically when backed by PG pool."""
        db_mgr = getattr(self._sync_run_repo, "_db", None)
        use_shared_tx = bool(
            cursor_advanced
            and next_cursor_str is not None
            and self._cursor_repo is not None
            and db_mgr is not None
            and getattr(db_mgr, "is_open", False)
        )
        if use_shared_tx:
            async with self._sync_run_repo.transaction() as tx_conn:
                assert self._cursor_repo is not None
                assert next_cursor_str is not None
                await self._cursor_repo.commit_cursor(
                    pipeline_id=str(pipeline.id),
                    cursor_field_path=cursor_window.field_path,
                    cursor_strategy=cursor_window.strategy,
                    cursor_canonical_type=cursor_window.canonical_type,
                    last_committed_cursor=next_cursor_str,
                    cursor_config_fingerprint=cursor_window.cursor_config_fingerprint,
                    pipeline_version=pipeline.pipelineVersion,
                    run_id=run_id,
                    expected_state_version=expected_state_version,
                    conn=tx_conn,
                )
                await self._sync_run_repo.finalize_run(
                    run_id,
                    status="completed",
                    counters=counters,
                    duration_ms=duration_ms,
                    error=None,
                    cursor_after=next_cursor_str,
                    cursor_advanced=True,
                    expected_claim_id=expected_claim_id,
                    metrics_patch=metrics_patch,
                    conn=tx_conn,
                )
            return

        if cursor_advanced and next_cursor_str is not None and self._cursor_repo is not None:
            await self._cursor_repo.commit_cursor(
                pipeline_id=str(pipeline.id),
                cursor_field_path=cursor_window.field_path,
                cursor_strategy=cursor_window.strategy,
                cursor_canonical_type=cursor_window.canonical_type,
                last_committed_cursor=next_cursor_str,
                cursor_config_fingerprint=cursor_window.cursor_config_fingerprint,
                pipeline_version=pipeline.pipelineVersion,
                run_id=run_id,
                expected_state_version=expected_state_version,
            )

        await self._sync_run_repo.finalize_run(
            run_id,
            status="completed",
            counters=counters,
            duration_ms=duration_ms,
            error=None,
            cursor_after=next_cursor_str,
            cursor_advanced=cursor_advanced,
            expected_claim_id=expected_claim_id,
            metrics_patch=metrics_patch,
        )


def summarize_counters_only(checkpoints: list[SyncCheckpointResponse]) -> SyncRunCounters:
    """Reconstruct truthful counters directly from committed/failed checkpoints."""
    from app.services.execution.reliability import reconstruct_counters_from_checkpoints

    return reconstruct_counters_from_checkpoints(checkpoints)
