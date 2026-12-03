"""Asynchronous PostgreSQL repository for durable sync_runs persistence."""

from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.base import BaseRepository, translate_db_error
from app.schemas.connection_test import ConnectorType
from app.schemas.pipelines import (
    IncrementalCursorStrategy,
    PipelineSyncMode,
    PipelineWriteStrategy,
)
from app.schemas.sync_runs import (
    SyncRunCounters,
    SyncRunErrorInfo,
    SyncRunErrorPhase,
    SyncRunResponse,
    SyncRunStatus,
    SyncRunTriggerType,
)

# Single PostgreSQL transaction advisory lock serializing global concurrency admission across
# manual triggers, scheduler job claims, and atomic scheduled dispatches.
GLOBAL_ADMISSION_LOCK_KEY = 842_011_001

_RUN_RETURNING_COLS = """
    id, pipeline_id, pipeline_version, mapping_id, mapping_version,
    trigger_type, status, sync_mode, write_strategy,
    source_connection_id, source_object_key,
    destination_connection_id, destination_object_key,
    execution_snapshot,
    rows_extracted, rows_transformed, rows_inserted, rows_updated,
    rows_skipped, rows_failed, batches_completed,
    duration_ms, error_code, error_message, error_phase,
    execution_metadata, cancel_requested_at, started_at, finished_at,
    created_at, updated_at,
    cursor_strategy, cursor_field_path, cursor_before, cursor_after, cursor_advanced,
    retry_attempt, max_retries, next_retry_at, last_retry_error_code,
    recovery_count, resumed_from_checkpoint_seq, last_resumed_at,
    idempotency_mode, intervention_reason, recovery_claim_id, recovery_lease_expires_at,
    extract_duration_ms, transform_duration_ms, write_duration_ms,
    retry_backoff_duration_ms, recovery_duration_ms,
    attempted_batches, retried_batches, replayed_batches,
    schedule_id, scheduled_job_id, scheduled_for, dispatch_delay_ms,
    initiated_by_user_id, initiated_by_type, cancelled_by_user_id,
    recovered_by_user_id, recovered_by_type
"""

_RUN_SELECT_COLS = """
    r.id, r.pipeline_id, r.pipeline_version, r.mapping_id, r.mapping_version,
    r.trigger_type, r.status, r.sync_mode, r.write_strategy,
    r.source_connection_id, r.source_object_key,
    r.destination_connection_id, r.destination_object_key,
    r.execution_snapshot,
    r.rows_extracted, r.rows_transformed, r.rows_inserted, r.rows_updated,
    r.rows_skipped, r.rows_failed, r.batches_completed,
    r.duration_ms, r.error_code, r.error_message, r.error_phase,
    r.execution_metadata, r.cancel_requested_at, r.started_at, r.finished_at,
    r.created_at, r.updated_at,
    r.cursor_strategy, r.cursor_field_path, r.cursor_before,
    r.cursor_after, r.cursor_advanced,
    r.retry_attempt, r.max_retries, r.next_retry_at, r.last_retry_error_code,
    r.recovery_count, r.resumed_from_checkpoint_seq, r.last_resumed_at,
    r.idempotency_mode, r.intervention_reason, r.recovery_claim_id, r.recovery_lease_expires_at,
    r.extract_duration_ms, r.transform_duration_ms, r.write_duration_ms,
    r.retry_backoff_duration_ms, r.recovery_duration_ms,
    r.attempted_batches, r.retried_batches, r.replayed_batches,
    r.schedule_id, r.scheduled_job_id, r.scheduled_for, r.dispatch_delay_ms,
    r.initiated_by_user_id, r.initiated_by_type, r.cancelled_by_user_id,
    r.recovered_by_user_id, r.recovered_by_type,
    p.name AS pipeline_name,
    u_init.email AS initiated_by_email
"""

_INSERT_RUN_SQL = """
    INSERT INTO sync_runs (
        id,
        pipeline_id,
        pipeline_version,
        mapping_id,
        mapping_version,
        trigger_type,
        status,
        sync_mode,
        write_strategy,
        source_connection_id,
        source_object_key,
        destination_connection_id,
        destination_object_key,
        execution_snapshot,
        execution_metadata,
        cursor_strategy,
        cursor_field_path,
        cursor_before,
        max_retries,
        idempotency_mode,
        schedule_id,
        scheduled_job_id,
        scheduled_for,
        dispatch_delay_ms,
        owner_instance_id,
        initiated_by_user_id,
        initiated_by_type
    )
    VALUES (
        %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s::uuid, %s::uuid, %s
    )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_SELECT_RUN_BY_ID_SQL = """
    SELECT __SEL__
    FROM sync_runs r
    JOIN pipelines p ON p.id = r.pipeline_id
    LEFT JOIN users u_init ON u_init.id = r.initiated_by_user_id
    WHERE r.id = %s
""".replace("__SEL__", _RUN_SELECT_COLS)

_COUNT_RUNS_BY_PIPELINE_SQL = """
    SELECT COUNT(*)
    FROM sync_runs
    WHERE pipeline_id = %s
      AND (%s::text IS NULL OR status = %s)
"""

_LIST_RUNS_BY_PIPELINE_SQL = """
    SELECT __SEL__
    FROM sync_runs r
    JOIN pipelines p ON p.id = r.pipeline_id
    LEFT JOIN users u_init ON u_init.id = r.initiated_by_user_id
    WHERE r.pipeline_id = %s
      AND (%s::text IS NULL OR r.status = %s)
    ORDER BY r.created_at DESC, r.id DESC
    LIMIT %s OFFSET %s
""".replace("__SEL__", _RUN_SELECT_COLS)

_MARK_RUNNING_SQL = """
    UPDATE sync_runs
    SET
        status = 'running',
        started_at = COALESCE(started_at, NOW()),
        next_retry_at = NULL,
        recovery_claim_id = COALESCE(%s::uuid, recovery_claim_id),
        recovery_lease_expires_at = CASE
            WHEN %s::uuid IS NOT NULL THEN NOW() + (%s || ' seconds')::interval
            ELSE recovery_lease_expires_at
        END,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('pending', 'retrying', 'recovering')
      AND (
          (%s::uuid IS NULL AND recovery_claim_id IS NULL)
          OR (
              recovery_claim_id = %s::uuid
              AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
          )
      )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_RENEW_EXECUTION_LEASE_SQL = """
    UPDATE sync_runs
    SET
        recovery_lease_expires_at = NOW() + (%s || ' seconds')::interval,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('running', 'recovering')
      AND recovery_claim_id = %s::uuid
      AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
    RETURNING id
"""

_UPDATE_COUNTERS_SQL = """
    UPDATE sync_runs
    SET
        rows_extracted = %s,
        rows_transformed = %s,
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        rows_failed = %s,
        batches_completed = %s,
        extract_duration_ms = COALESCE(%s, extract_duration_ms),
        transform_duration_ms = COALESCE(%s, transform_duration_ms),
        write_duration_ms = COALESCE(%s, write_duration_ms),
        retry_backoff_duration_ms = COALESCE(%s, retry_backoff_duration_ms),
        recovery_duration_ms = COALESCE(%s, recovery_duration_ms),
        attempted_batches = COALESCE(%s, attempted_batches),
        retried_batches = COALESCE(%s, retried_batches),
        replayed_batches = COALESCE(%s, replayed_batches),
        recovery_lease_expires_at = CASE
            WHEN recovery_claim_id IS NOT NULL THEN NOW() + (%s || ' seconds')::interval
            ELSE recovery_lease_expires_at
        END,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('running', 'recovering')
      AND (
          %s::uuid IS NULL
          OR (
              recovery_claim_id = %s::uuid
              AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
          )
      )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_MARK_RETRYING_SQL = """
    UPDATE sync_runs
    SET
        status = 'retrying',
        retry_attempt = %s,
        next_retry_at = %s,
        last_retry_error_code = %s,
        error_code = %s,
        error_message = %s,
        error_phase = %s,
        rows_extracted = %s,
        rows_transformed = %s,
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        rows_failed = %s,
        batches_completed = %s,
        extract_duration_ms = COALESCE(%s, extract_duration_ms),
        transform_duration_ms = COALESCE(%s, transform_duration_ms),
        write_duration_ms = COALESCE(%s, write_duration_ms),
        retry_backoff_duration_ms = COALESCE(%s, retry_backoff_duration_ms),
        recovery_duration_ms = COALESCE(%s, recovery_duration_ms),
        attempted_batches = COALESCE(%s, attempted_batches),
        retried_batches = COALESCE(%s, retried_batches),
        replayed_batches = COALESCE(%s, replayed_batches),
        recovery_lease_expires_at = CASE
            WHEN recovery_claim_id IS NOT NULL THEN NOW() + (%s || ' seconds')::interval
            ELSE recovery_lease_expires_at
        END,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('running', 'retrying', 'recovering')
      AND (
          %s::uuid IS NULL
          OR (
              recovery_claim_id = %s::uuid
              AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
          )
      )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_MARK_INTERVENTION_SQL = """
    UPDATE sync_runs
    SET
        status = 'intervention_required',
        rows_extracted = %s,
        rows_transformed = %s,
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        rows_failed = %s,
        batches_completed = %s,
        duration_ms = %s,
        error_code = %s,
        error_message = %s,
        error_phase = %s,
        intervention_reason = %s,
        intervention_action_at = NOW(),
        extract_duration_ms = COALESCE(%s, extract_duration_ms),
        transform_duration_ms = COALESCE(%s, transform_duration_ms),
        write_duration_ms = COALESCE(%s, write_duration_ms),
        retry_backoff_duration_ms = COALESCE(%s, retry_backoff_duration_ms),
        recovery_duration_ms = COALESCE(%s, recovery_duration_ms),
        attempted_batches = COALESCE(%s, attempted_batches),
        retried_batches = COALESCE(%s, retried_batches),
        replayed_batches = COALESCE(%s, replayed_batches),
        next_retry_at = NULL,
        recovery_claim_id = NULL,
        recovery_lease_expires_at = NULL,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('pending', 'running', 'retrying', 'recovering', 'intervention_required')
      AND (
          %s::uuid IS NULL
          OR (
              recovery_claim_id = %s::uuid
              AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
          )
      )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_FINALIZE_RUN_SQL = """
    UPDATE sync_runs
    SET
        status = %s,
        rows_extracted = %s,
        rows_transformed = %s,
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        rows_failed = %s,
        batches_completed = %s,
        duration_ms = %s,
        error_code = %s,
        error_message = %s,
        error_phase = %s,
        cursor_after = %s,
        cursor_advanced = %s,
        execution_metadata = CASE
            WHEN %s::jsonb IS NOT NULL THEN COALESCE(execution_metadata, '{}'::jsonb) || %s::jsonb
            ELSE execution_metadata
        END,
        extract_duration_ms = COALESCE(%s, extract_duration_ms),
        transform_duration_ms = COALESCE(%s, transform_duration_ms),
        write_duration_ms = COALESCE(%s, write_duration_ms),
        retry_backoff_duration_ms = COALESCE(%s, retry_backoff_duration_ms),
        recovery_duration_ms = COALESCE(%s, recovery_duration_ms),
        attempted_batches = COALESCE(%s, attempted_batches),
        retried_batches = COALESCE(%s, retried_batches),
        replayed_batches = COALESCE(%s, replayed_batches),
        next_retry_at = NULL,
        recovery_claim_id = NULL,
        recovery_lease_expires_at = NULL,
        finished_at = NOW(),
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('pending', 'running', 'retrying', 'recovering', 'intervention_required')
      AND (
          %s::uuid IS NULL
          OR (
              recovery_claim_id = %s::uuid
              AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
          )
      )
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_REQUEST_CANCEL_SQL = """
    UPDATE sync_runs
    SET
        cancel_requested_at = COALESCE(cancel_requested_at, NOW()),
        cancelled_by_user_id = COALESCE(cancelled_by_user_id, %s::uuid),
        status = CASE
            WHEN status IN ('pending', 'retrying', 'intervention_required') THEN 'cancelled'
            ELSE status
        END,
        finished_at = CASE
            WHEN status IN ('pending', 'retrying', 'intervention_required')
                THEN COALESCE(finished_at, NOW())
            ELSE finished_at
        END,
        next_retry_at = NULL,
        recovery_claim_id = CASE
            WHEN status IN ('pending', 'retrying', 'intervention_required') THEN NULL
            ELSE recovery_claim_id
        END,
        recovery_lease_expires_at = CASE
            WHEN status IN ('pending', 'retrying', 'intervention_required') THEN NULL
            ELSE recovery_lease_expires_at
        END,
        updated_at = NOW()
    WHERE id = %s
      AND status IN ('pending', 'running', 'retrying', 'recovering', 'intervention_required')
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_MARK_INTERRUPTED_SQL = """
    UPDATE sync_runs
    SET
        status = 'failed',
        error_code = COALESCE(error_code, 'PROCESS_INTERRUPTED'),
        error_message = COALESCE(
            error_message,
            'Execution process terminated before completion and did not finish cleanly.'
        ),
        error_phase = COALESCE(error_phase, 'lifecycle'),
        recovery_claim_id = NULL,
        recovery_lease_expires_at = NULL,
        finished_at = COALESCE(finished_at, NOW()),
        updated_at = NOW()
    WHERE status IN ('pending', 'running', 'retrying', 'recovering')
"""

_LIST_RECOVERABLE_SQL = """
    SELECT id
    FROM sync_runs
    WHERE status IN ('pending', 'running', 'retrying', 'recovering')
      AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at < NOW())
      AND NOT (
          status = 'pending'
          AND owner_instance_id IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM worker_instances wi
              WHERE wi.instance_id = sync_runs.owner_instance_id
                AND wi.status = 'active'
                AND wi.lease_expires_at >= NOW()
          )
      )
    ORDER BY created_at ASC, id ASC
    LIMIT %s
"""

_CLAIM_RECOVERY_SQL = """
    UPDATE sync_runs
    SET
        status = 'recovering',
        recovery_claim_id = %s::uuid,
        recovery_lease_expires_at = NOW() + (%s || ' seconds')::interval,
        owner_instance_id = COALESCE(%s::uuid, owner_instance_id),
        recovered_by_user_id = %s::uuid,
        recovered_by_type = %s,
        recovery_count = recovery_count + 1,
        last_resumed_at = NOW(),
        next_retry_at = NULL,
        updated_at = NOW()
    WHERE id = %s
      AND status = ANY(%s)
      AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at < NOW())
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_UPDATE_RESUMED_STATE_SQL = """
    UPDATE sync_runs
    SET
        resumed_from_checkpoint_seq = %s,
        idempotency_mode = COALESCE(%s, idempotency_mode),
        error_code = NULL,
        error_message = NULL,
        error_phase = NULL,
        intervention_reason = NULL,
        rows_extracted = %s,
        rows_transformed = %s,
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        rows_failed = %s,
        batches_completed = %s,
        execution_metadata = CASE
            WHEN %s::jsonb IS NOT NULL THEN COALESCE(execution_metadata, '{}'::jsonb) || %s::jsonb
            ELSE execution_metadata
        END,
        recovery_lease_expires_at = NOW() + (%s || ' seconds')::interval,
        updated_at = NOW()
    WHERE id = %s
      AND recovery_claim_id = %s::uuid
      AND (recovery_lease_expires_at IS NULL OR recovery_lease_expires_at >= NOW())
    RETURNING __RET__
""".replace("__RET__", _RUN_RETURNING_COLS)

_RELEASE_CLAIM_SQL = """
    UPDATE sync_runs
    SET
        recovery_claim_id = NULL,
        recovery_lease_expires_at = NULL,
        updated_at = NOW()
    WHERE id = %s
      AND recovery_claim_id = %s::uuid
"""


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _row_to_run(row: tuple[Any, ...]) -> SyncRunResponse:
    snapshot = dict(row[13]) if isinstance(row[13], dict) else {}
    exec_meta = dict(row[25]) if isinstance(row[25], dict) else {}
    error_code = str(row[22]) if row[22] is not None else None
    error_msg = str(row[23]) if row[23] is not None else None
    error_phase = cast(SyncRunErrorPhase | None, str(row[24]) if row[24] is not None else None)
    error_info = (
        SyncRunErrorInfo(
            code=error_code,
            message=error_msg or "Execution failed.",
            phase=error_phase,
        )
        if error_code is not None
        else None
    )
    src_type = snapshot.get("sourceConnectorType")
    dst_type = snapshot.get("destinationConnectorType")
    schedule_id = UUID(str(row[55])) if len(row) > 55 and row[55] is not None else None
    scheduled_job_id = UUID(str(row[56])) if len(row) > 56 and row[56] is not None else None
    scheduled_for = _as_utc(row[57]) if len(row) > 57 and row[57] is not None else None
    dispatch_delay_ms = int(row[58]) if len(row) > 58 and row[58] is not None else None
    initiated_by_user_id = UUID(str(row[59])) if len(row) > 59 and row[59] is not None else None
    initiated_by_type = (
        cast(Literal["user", "scheduler", "system"], str(row[60]))
        if len(row) > 60 and row[60] is not None
        else None
    )
    cancelled_by_user_id = UUID(str(row[61])) if len(row) > 61 and row[61] is not None else None
    recovered_by_user_id = UUID(str(row[62])) if len(row) > 62 and row[62] is not None else None
    recovered_by_type = (
        cast(Literal["user", "system"], str(row[63]))
        if len(row) > 63 and row[63] is not None
        else None
    )
    pipeline_name = str(row[64]) if len(row) > 64 and row[64] is not None else None
    initiated_by_email = str(row[65]) if len(row) > 65 and row[65] is not None else None
    cursor_strategy = (
        cast(IncrementalCursorStrategy, str(row[31]))
        if len(row) > 31 and row[31] is not None
        else None
    )
    cursor_field_path = str(row[32]) if len(row) > 32 and row[32] is not None else None
    cursor_before = str(row[33]) if len(row) > 33 and row[33] is not None else None
    cursor_after = str(row[34]) if len(row) > 34 and row[34] is not None else None
    cursor_advanced = bool(row[35]) if len(row) > 35 and row[35] is not None else False

    return SyncRunResponse(
        id=UUID(str(row[0])),
        pipelineId=UUID(str(row[1])),
        pipelineName=pipeline_name,
        pipelineVersion=int(row[2]),
        mappingId=UUID(str(row[3])),
        mappingVersion=int(row[4]),
        triggerType=cast(SyncRunTriggerType, str(row[5])),
        status=cast(SyncRunStatus, str(row[6])),
        syncMode=cast(PipelineSyncMode, str(row[7])),
        writeStrategy=cast(PipelineWriteStrategy, str(row[8])),
        cursorStrategy=cursor_strategy,
        cursorFieldPath=cursor_field_path,
        cursorBefore=cursor_before,
        cursorAfter=cursor_after,
        cursorAdvanced=cursor_advanced,
        sourceConnectionId=UUID(str(row[9])),
        sourceConnectorType=cast(ConnectorType | None, src_type),
        sourceObjectKey=str(row[10]),
        destinationConnectionId=UUID(str(row[11])),
        destinationConnectorType=cast(ConnectorType | None, dst_type),
        destinationObjectKey=str(row[12]),
        executionSnapshot=snapshot,
        counters=SyncRunCounters(
            rowsExtracted=int(row[14]),
            rowsTransformed=int(row[15]),
            rowsInserted=int(row[16]),
            rowsUpdated=int(row[17]),
            rowsSkipped=int(row[18]),
            rowsFailed=int(row[19]),
            batchesCompleted=int(row[20]),
        ),
        durationMs=int(row[21]) if row[21] is not None else None,
        error=error_info,
        executionMetadata=exec_meta,
        retryAttempt=int(row[36]) if len(row) > 36 and row[36] is not None else 0,
        maxRetries=int(row[37]) if len(row) > 37 and row[37] is not None else 0,
        nextRetryAt=_as_utc(row[38]) if len(row) > 38 and row[38] is not None else None,
        lastRetryErrorCode=str(row[39]) if len(row) > 39 and row[39] is not None else None,
        recoveryCount=int(row[40]) if len(row) > 40 and row[40] is not None else 0,
        resumedFromCheckpointSeq=(int(row[41]) if len(row) > 41 and row[41] is not None else None),
        lastResumedAt=_as_utc(row[42]) if len(row) > 42 and row[42] is not None else None,
        idempotencyMode=str(row[43]) if len(row) > 43 and row[43] is not None else None,
        interventionReason=str(row[44]) if len(row) > 44 and row[44] is not None else None,
        extractDurationMs=(int(row[47]) if len(row) > 47 and row[47] is not None else None),
        transformDurationMs=(int(row[48]) if len(row) > 48 and row[48] is not None else None),
        writeDurationMs=(int(row[49]) if len(row) > 49 and row[49] is not None else None),
        retryBackoffDurationMs=(int(row[50]) if len(row) > 50 and row[50] is not None else None),
        recoveryDurationMs=(int(row[51]) if len(row) > 51 and row[51] is not None else None),
        attemptedBatches=int(row[52]) if len(row) > 52 and row[52] is not None else 0,
        retriedBatches=int(row[53]) if len(row) > 53 and row[53] is not None else 0,
        replayedBatches=int(row[54]) if len(row) > 54 and row[54] is not None else 0,
        scheduleId=schedule_id,
        scheduledJobId=scheduled_job_id,
        scheduledFor=scheduled_for,
        dispatchDelayMs=dispatch_delay_ms,
        initiatedByUserId=initiated_by_user_id,
        initiatedByType=initiated_by_type,
        initiatedByEmail=initiated_by_email,
        cancelledByUserId=cancelled_by_user_id,
        recoveredByUserId=recovered_by_user_id,
        recoveredByType=recovered_by_type,
        cancelRequestedAt=_as_utc(row[26]) if row[26] is not None else None,
        startedAt=_as_utc(row[27]) if row[27] is not None else None,
        finishedAt=_as_utc(row[28]) if row[28] is not None else None,
        createdAt=_as_utc(row[29]),
        updatedAt=_as_utc(row[30]),
    )


def _timing_params(metrics_patch: dict[str, int | None] | None) -> tuple[int | None, ...]:
    patch = metrics_patch or {}
    return (
        patch.get("extractDurationMs"),
        patch.get("transformDurationMs"),
        patch.get("writeDurationMs"),
        patch.get("retryBackoffDurationMs"),
        patch.get("recoveryDurationMs"),
        patch.get("attemptedBatches"),
        patch.get("retriedBatches"),
        patch.get("replayedBatches"),
    )


class SyncRunRepository(BaseRepository):
    """Repository managing durable sync_runs lifecycle transitions, claims, and counters."""

    async def create_pending_run(
        self,
        *,
        pipeline_id: str,
        pipeline_version: int,
        mapping_id: str,
        mapping_version: int,
        trigger_type: SyncRunTriggerType = "manual",
        sync_mode: PipelineSyncMode = "full",
        write_strategy: PipelineWriteStrategy,
        source_connection_id: str,
        source_object_key: str,
        destination_connection_id: str,
        destination_object_key: str,
        execution_snapshot: dict[str, Any],
        execution_metadata: dict[str, Any] | None = None,
        cursor_strategy: IncrementalCursorStrategy | None = None,
        cursor_field_path: str | None = None,
        cursor_before: str | None = None,
        max_retries: int = 0,
        idempotency_mode: str | None = None,
        schedule_id: str | None = None,
        scheduled_job_id: str | None = None,
        scheduled_for: datetime | None = None,
        dispatch_delay_ms: int | None = None,
        max_concurrent_executions: int | None = None,
        owner_instance_id: str | None = None,
        initiated_by_user_id: str | None = None,
        initiated_by_type: Literal["user", "scheduler", "system"] | None = None,
        run_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse:
        """Create a pending execution run while enforcing per-pipeline and global admission."""
        record_id = run_id or str(uuid4())
        resolved_init_type = initiated_by_type or (
            "scheduler"
            if trigger_type == "scheduled"
            else ("user" if initiated_by_user_id else "system")
        )
        params = (
            record_id,
            pipeline_id,
            pipeline_version,
            mapping_id,
            mapping_version,
            trigger_type,
            sync_mode,
            write_strategy,
            source_connection_id,
            source_object_key,
            destination_connection_id,
            destination_object_key,
            Jsonb(execution_snapshot),
            Jsonb(execution_metadata or {}),
            cursor_strategy,
            cursor_field_path,
            cursor_before,
            max(0, max_retries),
            idempotency_mode,
            schedule_id,
            scheduled_job_id,
            scheduled_for,
            dispatch_delay_ms,
            owner_instance_id,
            initiated_by_user_id,
            resolved_init_type,
        )

        async def _run(active_conn: Any) -> SyncRunResponse:
            try:
                if max_concurrent_executions is not None:
                    await active_conn.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (GLOBAL_ADMISSION_LOCK_KEY,),
                    )
                    cur_pipe = await active_conn.execute(
                        """
                        SELECT id FROM sync_runs
                        WHERE pipeline_id = %s
                          AND status IN ('pending', 'running', 'retrying', 'recovering')
                        LIMIT 1
                        """,
                        (pipeline_id,),
                    )
                    if await cur_pipe.fetchone() is not None:
                        raise DatabaseConflictError(
                            "An execution run is already active for this pipeline.",
                            error_code="PIPELINE_RUN_ALREADY_ACTIVE",
                        )
                    cur_active = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM sync_runs
                        WHERE status IN ('pending', 'running', 'retrying', 'recovering')
                        """
                    )
                    row_active = await cur_active.fetchone()
                    active_count = int(row_active[0]) if row_active and row_active[0] else 0

                    reserved_claims = 0
                    cur_has_sched = await active_conn.execute(
                        "SELECT to_regclass('scheduled_execution_jobs')"
                    )
                    has_sched = await cur_has_sched.fetchone()
                    if has_sched is not None and has_sched[0] is not None:
                        cur_res = await active_conn.execute(
                            """
                            SELECT COUNT(*) FROM scheduled_execution_jobs
                            WHERE job_status = 'claimed'
                              AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
                            """
                        )
                        row_res = await cur_res.fetchone()
                        reserved_claims = int(row_res[0]) if row_res and row_res[0] else 0

                    if active_count + reserved_claims >= max_concurrent_executions:
                        raise DatabaseConflictError(
                            f"Global execution concurrency limit ({max_concurrent_executions}) "
                            "is currently saturated.",
                            error_code="GLOBAL_CONCURRENCY_LIMIT_REACHED",
                        )

                cur = await active_conn.execute(_INSERT_RUN_SQL, params)
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseError("Expected persisted sync run row was not returned.")
                return _row_to_run(row)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def get_by_id(
        self,
        run_id: str,
        *,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Load one execution run record by UUID, or None if not found."""

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_SELECT_RUN_BY_ID_SQL, (run_id,))
                row = await cur.fetchone()
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_by_scheduled_job_id(
        self, scheduled_job_id: str, *, conn: Any | None = None
    ) -> SyncRunResponse | None:
        """Return an existing sync run linked to `scheduled_job_id` for crash reconciliation."""
        sql_stmt = """
            SELECT __SEL__
            FROM sync_runs r
            JOIN pipelines p ON p.id = r.pipeline_id
            LEFT JOIN users u_init ON u_init.id = r.initiated_by_user_id
            WHERE r.scheduled_job_id = %s
        """.replace("__SEL__", _RUN_SELECT_COLS)

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(sql_stmt, (scheduled_job_id,))
                row = await cur.fetchone()
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def count_active_runs(
        self,
        *,
        trigger_type: SyncRunTriggerType | None = None,
        conn: Any | None = None,
    ) -> int:
        """Count currently active sync runs (optionally filtered by manual vs scheduled)."""
        sql_stmt = """
            SELECT COUNT(*)
            FROM sync_runs
            WHERE status IN ('pending', 'running', 'retrying', 'recovering')
              AND (%s::text IS NULL OR trigger_type = %s)
        """

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(sql_stmt, (trigger_type, trigger_type))
                row = await cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_recovery_lease_info(
        self,
        run_id: str,
        *,
        conn: Any | None = None,
    ) -> tuple[str | None, datetime | None] | None:
        """Return (recovery_claim_id, recovery_lease_expires_at) without exposing internals."""

        async def _run(active_conn: Any) -> tuple[str | None, datetime | None] | None:
            cur = await active_conn.execute(
                "SELECT recovery_claim_id, recovery_lease_expires_at FROM sync_runs WHERE id = %s",
                (run_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return (
                str(row[0]) if row[0] is not None else None,
                _as_utc(row[1]) if row[1] is not None else None,
            )

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def list_by_pipeline(
        self,
        pipeline_id: str,
        *,
        status_filter: SyncRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncRunResponse], int]:
        """List runs for a given pipeline ordered newest-first with total count."""

        async def _run(active_conn: Any) -> tuple[list[SyncRunResponse], int]:
            try:
                count_cur = await active_conn.execute(
                    _COUNT_RUNS_BY_PIPELINE_SQL,
                    (pipeline_id, status_filter, status_filter),
                )
                count_row = await count_cur.fetchone()
                total = int(count_row[0]) if count_row is not None else 0

                list_cur = await active_conn.execute(
                    _LIST_RUNS_BY_PIPELINE_SQL,
                    (pipeline_id, status_filter, status_filter, limit, offset),
                )
                rows = await list_cur.fetchall()
                return [_row_to_run(row) for row in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def mark_running(
        self,
        run_id: str,
        *,
        claim_id: str | None = None,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Transition a pending/retrying/recovering run to running with optional worker claim."""
        params = (
            claim_id,
            claim_id,
            max(1, lease_seconds),
            run_id,
            expected_claim_id,
            expected_claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_MARK_RUNNING_SQL, params)
                row = await cur.fetchone()
                if row is None and expected_claim_id is not None:
                    raise DatabaseConflictError(
                        "Run execution lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def renew_execution_lease(
        self,
        run_id: str,
        *,
        claim_id: str,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> bool:
        """Extend an active execution lease only if owned and unexpired."""
        params = (max(1, lease_seconds), run_id, claim_id)

        async def _run(active_conn: Any) -> bool:
            try:
                cur = await active_conn.execute(_RENEW_EXECUTION_LEASE_SQL, params)
                return (await cur.fetchone()) is not None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def update_progress(
        self,
        run_id: str,
        counters: SyncRunCounters,
        *,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        metrics_patch: dict[str, int | None] | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Persist batch execution counters while renewing any active execution/recovery lease."""
        params = (
            counters.rowsExtracted,
            counters.rowsTransformed,
            counters.rowsInserted,
            counters.rowsUpdated,
            counters.rowsSkipped,
            counters.rowsFailed,
            counters.batchesCompleted,
            *_timing_params(metrics_patch),
            max(1, lease_seconds),
            run_id,
            expected_claim_id,
            expected_claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_UPDATE_COUNTERS_SQL, params)
                row = await cur.fetchone()
                if row is None and expected_claim_id is not None:
                    raise DatabaseConflictError(
                        "Run recovery lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def mark_retrying(
        self,
        run_id: str,
        *,
        retry_attempt: int,
        next_retry_at: datetime,
        error: SyncRunErrorInfo,
        counters: SyncRunCounters,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        metrics_patch: dict[str, int | None] | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Persist transient retry state and backoff timestamp without finalizing the run."""
        params = (
            retry_attempt,
            next_retry_at,
            error.code,
            error.code,
            error.message,
            error.phase,
            counters.rowsExtracted,
            counters.rowsTransformed,
            counters.rowsInserted,
            counters.rowsUpdated,
            counters.rowsSkipped,
            counters.rowsFailed,
            counters.batchesCompleted,
            *_timing_params(metrics_patch),
            max(10, lease_seconds),
            run_id,
            expected_claim_id,
            expected_claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_MARK_RETRYING_SQL, params)
                row = await cur.fetchone()
                if row is None and expected_claim_id is not None:
                    raise DatabaseConflictError(
                        "Run recovery lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def mark_intervention_required(
        self,
        run_id: str,
        *,
        counters: SyncRunCounters,
        duration_ms: int,
        error: SyncRunErrorInfo,
        intervention_reason: str,
        expected_claim_id: str | None = None,
        metrics_patch: dict[str, int | None] | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Pause run in intervention_required status when automatic replay is unsafe/exhausted."""
        params = (
            counters.rowsExtracted,
            counters.rowsTransformed,
            counters.rowsInserted,
            counters.rowsUpdated,
            counters.rowsSkipped,
            counters.rowsFailed,
            counters.batchesCompleted,
            max(0, duration_ms),
            error.code,
            error.message,
            error.phase,
            intervention_reason[:500],
            *_timing_params(metrics_patch),
            run_id,
            expected_claim_id,
            expected_claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_MARK_INTERVENTION_SQL, params)
                row = await cur.fetchone()
                if row is None and expected_claim_id is not None:
                    raise DatabaseConflictError(
                        "Run recovery lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def finalize_run(
        self,
        run_id: str,
        *,
        status: Literal["completed", "failed", "cancelled"],
        counters: SyncRunCounters,
        duration_ms: int,
        error: SyncRunErrorInfo | None = None,
        cursor_after: str | None = None,
        cursor_advanced: bool = False,
        expected_claim_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        metrics_patch: dict[str, int | None] | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Persist final terminal run status, counters, duration, and sanitized error."""
        patch_json = Jsonb(metadata_patch) if metadata_patch is not None else None
        params = (
            status,
            counters.rowsExtracted,
            counters.rowsTransformed,
            counters.rowsInserted,
            counters.rowsUpdated,
            counters.rowsSkipped,
            counters.rowsFailed,
            counters.batchesCompleted,
            max(0, duration_ms),
            error.code if error is not None else None,
            error.message if error is not None else None,
            error.phase if error is not None else None,
            cursor_after,
            cursor_advanced,
            patch_json,
            patch_json,
            *_timing_params(metrics_patch),
            run_id,
            expected_claim_id,
            expected_claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_FINALIZE_RUN_SQL, params)
                row = await cur.fetchone()
                if row is None and expected_claim_id is not None:
                    raise DatabaseConflictError(
                        "Run recovery lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def list_recoverable_run_ids(
        self,
        *,
        limit: int = 50,
        conn: Any | None = None,
    ) -> list[str]:
        """Find runs left active/unsettled whose recovery lease is unset or expired."""

        async def _run(active_conn: Any) -> list[str]:
            try:
                cur = await active_conn.execute(_LIST_RECOVERABLE_SQL, (limit,))
                rows = await cur.fetchall()
                return [str(r[0]) for r in rows]
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def claim_run_for_recovery(
        self,
        run_id: str,
        *,
        claim_id: str,
        lease_seconds: int = 120,
        allow_from_statuses: tuple[str, ...] = ("pending", "running", "retrying", "recovering"),
        max_concurrent_executions: int | None = None,
        owner_instance_id: str | None = None,
        recovered_by_user_id: str | None = None,
        recovered_by_type: Literal["user", "system"] | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Atomically claim a run with lease fencing and global concurrency admission control."""
        resolved_rec_type = recovered_by_type or ("user" if recovered_by_user_id else "system")
        params = (
            claim_id,
            max(1, lease_seconds),
            owner_instance_id,
            recovered_by_user_id,
            resolved_rec_type,
            run_id,
            list(allow_from_statuses),
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                if max_concurrent_executions is not None:
                    await active_conn.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (GLOBAL_ADMISSION_LOCK_KEY,),
                    )
                    cur_active = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM sync_runs
                        WHERE status IN ('pending', 'running', 'retrying', 'recovering')
                          AND id <> %s
                        """,
                        (run_id,),
                    )
                    row_active = await cur_active.fetchone()
                    active_count = int(row_active[0]) if row_active and row_active[0] else 0

                    reserved_claims = 0
                    cur_has_sched = await active_conn.execute(
                        "SELECT to_regclass('scheduled_execution_jobs')"
                    )
                    has_sched = await cur_has_sched.fetchone()
                    if has_sched is not None and has_sched[0] is not None:
                        cur_res = await active_conn.execute(
                            """
                            SELECT COUNT(*) FROM scheduled_execution_jobs
                            WHERE job_status = 'claimed'
                              AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
                            """
                        )
                        row_res = await cur_res.fetchone()
                        reserved_claims = int(row_res[0]) if row_res and row_res[0] else 0

                    if active_count + reserved_claims >= max_concurrent_executions:
                        raise DatabaseConflictError(
                            f"Global execution concurrency limit ({max_concurrent_executions}) "
                            "prevents claiming additional recovery execution.",
                            error_code="GLOBAL_CONCURRENCY_LIMIT_REACHED",
                        )

                cur = await active_conn.execute(_CLAIM_RECOVERY_SQL, params)
                row = await cur.fetchone()
                return _row_to_run(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def register_worker_instance(
        self,
        instance_id: str,
        *,
        host_label: str = "",
        lease_seconds: int = 60,
        conn: Any | None = None,
    ) -> None:
        """Register or refresh an active backend execution worker instance."""
        sql_stmt = """
            INSERT INTO worker_instances (
                instance_id, host_label, status, started_at, last_heartbeat_at, lease_expires_at
            )
            VALUES (%s::uuid, %s, 'active', NOW(), NOW(), NOW() + (%s || ' seconds')::interval)
            ON CONFLICT (instance_id) DO UPDATE SET
                host_label = EXCLUDED.host_label,
                status = 'active',
                last_heartbeat_at = NOW(),
                lease_expires_at = EXCLUDED.lease_expires_at
        """

        async def _run(active_conn: Any) -> None:
            try:
                await active_conn.execute(
                    sql_stmt, (instance_id, host_label[:255], max(1, lease_seconds))
                )
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            await _run(conn)
            return
        async with self.transaction() as tx_conn:
            await _run(tx_conn)

    async def heartbeat_worker_instance(
        self,
        instance_id: str,
        *,
        lease_seconds: int = 60,
        conn: Any | None = None,
    ) -> None:
        """Renew the heartbeat lease for a live backend worker instance."""
        sql_stmt = """
            UPDATE worker_instances
            SET
                status = 'active',
                last_heartbeat_at = NOW(),
                lease_expires_at = NOW() + (%s || ' seconds')::interval
            WHERE instance_id = %s::uuid
        """

        async def _run(active_conn: Any) -> None:
            try:
                await active_conn.execute(sql_stmt, (max(1, lease_seconds), instance_id))
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            await _run(conn)
            return
        async with self.transaction() as tx_conn:
            await _run(tx_conn)

    async def stop_worker_instance(
        self,
        instance_id: str,
        *,
        conn: Any | None = None,
    ) -> None:
        """Mark a cleanly shutting-down backend worker instance as stopped."""
        sql_stmt = """
            UPDATE worker_instances
            SET status = 'stopped', lease_expires_at = NOW()
            WHERE instance_id = %s::uuid
        """

        async def _run(active_conn: Any) -> None:
            try:
                await active_conn.execute(sql_stmt, (instance_id,))
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            await _run(conn)
            return
        async with self.transaction() as tx_conn:
            await _run(tx_conn)

    async def update_resumed_state(
        self,
        run_id: str,
        *,
        claim_id: str,
        resumed_from_seq: int,
        counters: SyncRunCounters,
        idempotency_mode: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Persist reconstructed counters and resume checkpoint marker under active claim."""
        patch_json = Jsonb(metadata_patch) if metadata_patch is not None else None
        params = (
            resumed_from_seq,
            idempotency_mode,
            counters.rowsExtracted,
            counters.rowsTransformed,
            counters.rowsInserted,
            counters.rowsUpdated,
            counters.rowsSkipped,
            counters.rowsFailed,
            counters.batchesCompleted,
            patch_json,
            patch_json,
            max(1, lease_seconds),
            run_id,
            claim_id,
        )

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_UPDATE_RESUMED_STATE_SQL, params)
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseConflictError(
                        "Run recovery lease expired or was superseded by another worker.",
                        error_code="STALE_RECOVERY_CLAIM",
                    )
                return _row_to_run(row)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def release_recovery_claim(
        self,
        run_id: str,
        *,
        claim_id: str,
        conn: Any | None = None,
    ) -> None:
        """Release a held recovery claim on controlled exit if still owned."""

        async def _run(active_conn: Any) -> None:
            try:
                await active_conn.execute(_RELEASE_CLAIM_SQL, (run_id, claim_id))
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            await _run(conn)
            return
        async with self.transaction() as tx_conn:
            await _run(tx_conn)

    async def request_cancel(
        self,
        run_id: str,
        *,
        cancelled_by_user_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        """Mark cancellation requested; cancels immediately if waiting, raises if terminal."""

        async def _run(active_conn: Any) -> SyncRunResponse | None:
            try:
                cur = await active_conn.execute(_REQUEST_CANCEL_SQL, (cancelled_by_user_id, run_id))
                row = await cur.fetchone()
                if row is not None:
                    return _row_to_run(row)
                existing = await self.get_by_id(run_id, conn=active_conn)
                if existing is None:
                    return None
                raise DatabaseConflictError(
                    f"Sync run '{existing.id}' is already in terminal state '{existing.status}'.",
                    error_code="RUN_ALREADY_TERMINAL",
                )
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def mark_interrupted_runs_failed(self, *, conn: Any | None = None) -> int:
        """Mark any orphaned active runs from an interrupted process as failed."""

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(_MARK_INTERRUPTED_SQL)
                return int(cur.rowcount or 0)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)
