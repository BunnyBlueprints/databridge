"""API, lifecycle, live PostgreSQL 16, and live MongoDB 8.0 execution engine tests."""

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pymongo
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from app.core.config import Settings
from app.db.errors import DatabaseConflictError
from app.db.migrations import MigrationRunner
from app.db.pool import DatabaseManager
from app.main import create_app
from app.repositories.cursors import PipelineCursorRecord
from app.schemas.connections import SqlPersistentConfig
from app.schemas.monitoring import (
    ConnectorMetricsBreakdown,
    MonitoringTrendBucket,
    StatusCountBreakdown,
    SyncExecutionLogResponse,
)
from app.schemas.schedules import (
    PipelineScheduleResponse,
    ScheduledExecutionJobResponse,
    describe_schedule,
    format_occurrence_key,
)
from app.schemas.sync_runs import (
    SyncCheckpointResponse,
    SyncCheckpointStateCounts,
    SyncRunCounters,
    SyncRunErrorInfo,
    SyncRunResponse,
    SyncRunStatus,
)
from app.services.credential_encryption import (
    CredentialEncryptionService,
    EncryptedCredential,
    SqlStoredCredentials,
)
from app.services.execution.errors import SyncExecutionError
from app.services.execution.extractors import (
    ExtractorContext,
    ExtractorRegistry,
    PostgresSourceExtractor,
)
from app.services.execution.reliability import RetryPolicy
from app.services.execution.service import SyncExecutionService
from app.services.execution.writers import (
    DestinationWriterRegistry,
    WriteBatchResult,
    WriterContext,
)
from app.services.monitoring import MonitoringService
from app.services.scheduling import PipelineSchedulerService
from tests.auth_helpers import login_live_test_client
from tests.test_pipelines_api import _build_offline_app_fixture

_TEST_DB_URL = os.environ.get("DATABRIDGE_TEST_DATABASE_URL", "")
_TEST_MONGO_URI = os.environ.get("DATABRIDGE_TEST_MONGO_URI", "")
_TEST_MASTER_KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _apply_metrics_patch(metrics_patch: dict[str, int | None] | None) -> dict[str, Any]:
    if not metrics_patch:
        return {}
    allowed_fields = (
        "extractDurationMs",
        "transformDurationMs",
        "writeDurationMs",
        "retryBackoffDurationMs",
        "recoveryDurationMs",
        "attemptedBatches",
        "retriedBatches",
        "replayedBatches",
    )
    return {
        k: metrics_patch[k]
        for k in allowed_fields
        if k in metrics_patch and metrics_patch[k] is not None
    }


class _InMemorySyncRunRepo:
    def __init__(self, pipeline_names: dict[str, str] | None = None) -> None:
        self.runs: dict[str, SyncRunResponse] = {}
        self.claims: dict[str, tuple[str | None, datetime | None]] = {}
        self._pipeline_names = pipeline_names or {}

    async def create_pending_run(
        self,
        *,
        pipeline_id: str,
        pipeline_version: int,
        mapping_id: str,
        mapping_version: int,
        trigger_type: str = "manual",
        sync_mode: str = "full",
        write_strategy: str,
        source_connection_id: str,
        source_object_key: str,
        destination_connection_id: str,
        destination_object_key: str,
        execution_snapshot: dict[str, Any],
        execution_metadata: dict[str, Any] | None = None,
        cursor_strategy: str | None = None,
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
        run_id: str | None = None,
        initiated_by_user_id: str | None = None,
        initiated_by_type: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse:
        del conn, owner_instance_id
        for existing in self.runs.values():
            if str(existing.pipelineId) == pipeline_id and existing.status in (
                "pending",
                "running",
                "retrying",
                "recovering",
                "intervention_required",
            ):
                raise DatabaseConflictError(
                    error_code="PIPELINE_RUN_ALREADY_ACTIVE",
                    message=(
                        "Another sync run is already active or awaiting intervention "
                        "for this pipeline."
                    ),
                )
        if max_concurrent_executions is not None:
            active_count = sum(
                1
                for existing in self.runs.values()
                if existing.status in ("pending", "running", "retrying", "recovering")
            )
            if active_count >= max_concurrent_executions:
                raise DatabaseConflictError(
                    error_code="GLOBAL_CONCURRENCY_LIMIT_REACHED",
                    message="Global concurrency limit reached.",
                )

        now = datetime.now(UTC)
        rid = uuid.UUID(run_id) if run_id else uuid.uuid4()
        rec = SyncRunResponse(
            id=rid,
            pipelineId=uuid.UUID(pipeline_id),
            pipelineName=self._pipeline_names.get(pipeline_id),
            pipelineVersion=pipeline_version,
            mappingId=uuid.UUID(mapping_id),
            mappingVersion=mapping_version,
            triggerType=trigger_type,  # type: ignore[arg-type]
            status="pending",
            syncMode=sync_mode,  # type: ignore[arg-type]
            writeStrategy=write_strategy,  # type: ignore[arg-type]
            cursorStrategy=cursor_strategy,  # type: ignore[arg-type]
            cursorFieldPath=cursor_field_path,
            cursorBefore=cursor_before,
            cursorAfter=None,
            cursorAdvanced=False,
            sourceConnectionId=uuid.UUID(source_connection_id),
            sourceConnectorType=execution_snapshot.get("sourceConnectorType"),
            sourceObjectKey=source_object_key,
            destinationConnectionId=uuid.UUID(destination_connection_id),
            destinationConnectorType=execution_snapshot.get("destinationConnectorType"),
            destinationObjectKey=destination_object_key,
            executionSnapshot=execution_snapshot,
            counters=SyncRunCounters(),
            durationMs=None,
            error=None,
            executionMetadata=execution_metadata or {},
            cancelRequestedAt=None,
            retryAttempt=0,
            maxRetries=max_retries,
            scheduleId=uuid.UUID(schedule_id) if schedule_id else None,
            scheduledJobId=uuid.UUID(scheduled_job_id) if scheduled_job_id else None,
            scheduledFor=scheduled_for,
            dispatchDelayMs=dispatch_delay_ms,
            nextRetryAt=None,
            recoveryCount=0,
            resumedFromCheckpointSeq=None,
            idempotencyMode=idempotency_mode,
            interventionReason=None,
            initiatedByUserId=uuid.UUID(initiated_by_user_id) if initiated_by_user_id else None,
            initiatedByType=(initiated_by_type or ("user" if initiated_by_user_id else "system")),  # type: ignore[arg-type]
            startedAt=None,
            finishedAt=None,
            createdAt=now,
            updatedAt=now,
        )
        self.runs[str(rid)] = rec
        self.claims[str(rid)] = (None, None)
        return rec

    async def get_by_id(self, run_id: str, conn: Any | None = None) -> SyncRunResponse | None:
        del conn
        return self.runs.get(run_id)

    async def count_active_runs(
        self, *, trigger_type: str | None = None, conn: Any | None = None
    ) -> int:
        del conn
        return sum(
            1
            for r in self.runs.values()
            if r.status in ("pending", "running", "retrying", "recovering")
            and (trigger_type is None or r.triggerType == trigger_type)
        )

    async def get_recovery_lease_info(
        self, run_id: str, conn: Any | None = None
    ) -> tuple[str | None, datetime | None] | None:
        del conn
        if run_id not in self.runs:
            return None
        return self.claims.get(run_id, (None, None))

    def _assert_claim(self, run_id: str, expected_claim_id: str | None) -> None:
        if expected_claim_id is None:
            return
        cur_claim, cur_exp = self.claims.get(run_id, (None, None))
        if cur_claim != expected_claim_id or (cur_exp is not None and cur_exp < datetime.now(UTC)):
            raise DatabaseConflictError(
                error_code="STALE_RECOVERY_CLAIM",
                message="Sync run ownership lease was lost or reclaimed by another worker.",
            )

    async def renew_execution_lease(
        self,
        run_id: str,
        *,
        claim_id: str,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> bool:
        del conn
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in ("running", "recovering"):
            return False
        now = datetime.now(UTC)
        cur_claim, cur_exp = self.claims.get(run_id, (None, None))
        if cur_claim != claim_id or (cur_exp is not None and cur_exp < now):
            return False
        self.claims[run_id] = (claim_id, now + timedelta(seconds=lease_seconds))
        return True

    async def register_worker_instance(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def heartbeat_worker_instance(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def stop_worker_instance(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def list_by_pipeline(
        self,
        pipeline_id: str,
        *,
        status_filter: SyncRunStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SyncRunResponse], int]:
        filtered = [
            r
            for r in self.runs.values()
            if str(r.pipelineId) == pipeline_id
            and (status_filter is None or r.status == status_filter)
        ]
        filtered.sort(key=lambda r: (r.createdAt, str(r.id)), reverse=True)
        return filtered[offset : offset + limit], len(filtered)

    async def mark_running(
        self,
        run_id: str,
        *,
        claim_id: str | None = None,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        cur = self.runs.get(run_id)
        if cur is None:
            return None
        if expected_claim_id is not None:
            self._assert_claim(run_id, expected_claim_id)
        elif cur.status not in ("pending", "retrying", "recovering"):
            return None
        now = datetime.now(UTC)
        upd = cur.model_copy(
            update={
                "status": "running",
                "nextRetryAt": None,
                "startedAt": cur.startedAt or now,
                "updatedAt": now,
            }
        )
        self.runs[run_id] = upd
        if claim_id is not None:
            self.claims[run_id] = (claim_id, now + timedelta(seconds=lease_seconds))
        return upd

    async def update_progress(
        self,
        run_id: str,
        counters: SyncRunCounters,
        *,
        metrics_patch: dict[str, int | None] | None = None,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        self._assert_claim(run_id, expected_claim_id)
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in ("running", "recovering"):
            return None
        now = datetime.now(UTC)
        upd_fields: dict[str, Any] = {"counters": counters, "updatedAt": now}
        upd_fields.update(_apply_metrics_patch(metrics_patch))
        upd = cur.model_copy(update=upd_fields)
        self.runs[run_id] = upd
        if expected_claim_id is not None:
            self.claims[run_id] = (expected_claim_id, now + timedelta(seconds=lease_seconds))
        return upd

    async def mark_retrying(
        self,
        run_id: str,
        *,
        retry_attempt: int,
        next_retry_at: datetime,
        error: SyncRunErrorInfo,
        counters: SyncRunCounters,
        metrics_patch: dict[str, int | None] | None = None,
        expected_claim_id: str | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        self._assert_claim(run_id, expected_claim_id)
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in ("running", "retrying", "recovering"):
            return None
        now = datetime.now(UTC)
        upd_fields: dict[str, Any] = {
            "status": "retrying",
            "retryAttempt": retry_attempt,
            "nextRetryAt": next_retry_at,
            "lastRetryErrorCode": error.code,
            "error": error,
            "counters": counters,
            "updatedAt": now,
        }
        upd_fields.update(_apply_metrics_patch(metrics_patch))
        upd = cur.model_copy(update=upd_fields)
        self.runs[run_id] = upd
        if expected_claim_id is not None:
            self.claims[run_id] = (expected_claim_id, now + timedelta(seconds=lease_seconds))
        return upd

    async def mark_intervention_required(
        self,
        run_id: str,
        *,
        counters: SyncRunCounters,
        duration_ms: int,
        error: SyncRunErrorInfo,
        intervention_reason: str,
        metrics_patch: dict[str, int | None] | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        self._assert_claim(run_id, expected_claim_id)
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in ("pending", "running", "retrying", "recovering"):
            return None
        now = datetime.now(UTC)
        upd_fields: dict[str, Any] = {
            "status": "intervention_required",
            "counters": counters,
            "durationMs": duration_ms,
            "error": error,
            "interventionReason": intervention_reason,
            "nextRetryAt": None,
            "updatedAt": now,
        }
        upd_fields.update(_apply_metrics_patch(metrics_patch))
        upd = cur.model_copy(update=upd_fields)
        self.runs[run_id] = upd
        self.claims[run_id] = (None, None)
        return upd

    async def finalize_run(
        self,
        run_id: str,
        *,
        status: str,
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
        del conn
        self._assert_claim(run_id, expected_claim_id)
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in (
            "pending",
            "running",
            "retrying",
            "recovering",
            "intervention_required",
        ):
            return None
        now = datetime.now(UTC)
        meta = dict(cur.executionMetadata)
        if metadata_patch:
            meta.update(metadata_patch)
        upd_fields: dict[str, Any] = {
            "status": status,
            "counters": counters,
            "durationMs": duration_ms,
            "error": error,
            "cursorAfter": cursor_after,
            "cursorAdvanced": cursor_advanced,
            "executionMetadata": meta,
            "nextRetryAt": None,
            "finishedAt": now,
            "updatedAt": now,
        }
        upd_fields.update(_apply_metrics_patch(metrics_patch))
        upd = cur.model_copy(update=upd_fields)
        self.runs[run_id] = upd
        self.claims[run_id] = (None, None)
        return upd

    async def request_cancel(
        self,
        run_id: str,
        *,
        cancelled_by_user_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        cur = self.runs.get(run_id)
        if cur is None:
            return None
        if cur.status not in ("pending", "running", "retrying", "recovering"):
            raise DatabaseConflictError(
                error_code="RUN_ALREADY_TERMINAL",
                message="Sync run has already reached a terminal state and cannot be cancelled.",
            )
        now = datetime.now(UTC)
        next_status = "cancelled" if cur.status in ("pending", "recovering") else cur.status
        upd = cur.model_copy(
            update={
                "status": next_status,
                "cancelRequestedAt": cur.cancelRequestedAt or now,
                "cancelledByUserId": cur.cancelledByUserId
                or (uuid.UUID(cancelled_by_user_id) if cancelled_by_user_id else None),
                "finishedAt": now if next_status == "cancelled" else cur.finishedAt,
                "updatedAt": now,
            }
        )
        self.runs[run_id] = upd
        return upd

    async def list_recoverable_run_ids(
        self, *, limit: int = 50, conn: Any | None = None
    ) -> list[str]:
        del conn
        now = datetime.now(UTC)
        ids: list[str] = []
        for rid, cur in sorted(self.runs.items(), key=lambda kv: kv[1].createdAt):
            if cur.status not in ("pending", "running", "retrying", "recovering"):
                continue
            claim_id, exp = self.claims.get(rid, (None, None))
            if claim_id is None or exp is None or exp < now:
                ids.append(rid)
        return ids[:limit]

    async def claim_run_for_recovery(
        self,
        run_id: str,
        *,
        claim_id: str,
        lease_seconds: int = 120,
        allow_from_statuses: tuple[str, ...] = (
            "pending",
            "running",
            "retrying",
            "recovering",
        ),
        max_concurrent_executions: int | None = None,
        owner_instance_id: str | None = None,
        recovered_by_user_id: str | None = None,
        recovered_by_type: str | None = None,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn, max_concurrent_executions, owner_instance_id
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in allow_from_statuses:
            return None
        now = datetime.now(UTC)
        existing_claim, existing_exp = self.claims.get(run_id, (None, None))
        if existing_claim is not None and existing_exp is not None and existing_exp >= now:
            return None
        self.claims[run_id] = (claim_id, now + timedelta(seconds=lease_seconds))
        upd = cur.model_copy(
            update={
                "status": "recovering",
                "recoveryCount": cur.recoveryCount + 1,
                "interventionReason": None,
                "recoveredByUserId": (
                    uuid.UUID(recovered_by_user_id) if recovered_by_user_id else None
                ),
                "recoveredByType": recovered_by_type
                or ("user" if recovered_by_user_id else "system"),
                "updatedAt": now,
            }
        )
        self.runs[run_id] = upd
        return upd

    async def update_resumed_state(
        self,
        run_id: str,
        *,
        claim_id: str,
        resumed_from_seq: int | None,
        counters: SyncRunCounters,
        idempotency_mode: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        lease_seconds: int = 120,
        conn: Any | None = None,
    ) -> SyncRunResponse | None:
        del conn
        self._assert_claim(run_id, claim_id)
        cur = self.runs.get(run_id)
        if cur is None or cur.status not in ("recovering", "running"):
            return None
        now = datetime.now(UTC)
        meta = dict(cur.executionMetadata)
        if metadata_patch:
            meta.update(metadata_patch)
        upd = cur.model_copy(
            update={
                "resumedFromCheckpointSeq": resumed_from_seq,
                "lastResumedAt": now,
                "counters": counters,
                "idempotencyMode": idempotency_mode or cur.idempotencyMode,
                "executionMetadata": meta,
                "updatedAt": now,
            }
        )
        self.runs[run_id] = upd
        self.claims[run_id] = (claim_id, now + timedelta(seconds=lease_seconds))
        return upd

    async def release_recovery_claim(
        self, run_id: str, *, claim_id: str, conn: Any | None = None
    ) -> None:
        del conn
        cur_claim, _ = self.claims.get(run_id, (None, None))
        if cur_claim == claim_id:
            self.claims[run_id] = (None, None)

    async def mark_interrupted_runs_failed(self) -> int:
        count = 0
        now = datetime.now(UTC)
        for rid, cur in list(self.runs.items()):
            if cur.status in ("pending", "running", "retrying", "recovering"):
                self.runs[rid] = cur.model_copy(
                    update={
                        "status": "failed",
                        "error": SyncRunErrorInfo(
                            code="PROCESS_INTERRUPTED",
                            message=(
                                "Execution process terminated before completion "
                                "and did not finish cleanly."
                            ),
                            phase="lifecycle",
                        ),
                        "finishedAt": now,
                        "updatedAt": now,
                    }
                )
                count += 1
        return count


class _InMemoryCheckpointRepo:
    def __init__(self) -> None:
        self.checkpoints: dict[str, SyncCheckpointResponse] = {}

    async def insert_checkpoint(
        self,
        *,
        run_id: str,
        pipeline_id: str,
        sequence_no: int,
        idempotency_key: str,
        checkpoint_state: str = "processing",
        source_boundary: dict[str, Any],
        snapshot_fingerprint: str,
        rows_extracted: int,
        rows_transformed: int,
        write_outcome: str = "in_flight",
        idempotency_strategy: str,
        recovery_metadata: dict[str, Any] | None = None,
        checkpoint_id: str | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse:
        del conn, expected_claim_id
        for existing in self.checkpoints.values():
            if str(existing.runId) == run_id and (
                existing.sequenceNo == sequence_no or existing.idempotencyKey == idempotency_key
            ):
                raise DatabaseConflictError(
                    error_code="DUPLICATE_CHECKPOINT",
                    message=(
                        "Checkpoint sequence number or idempotency key already exists "
                        "for this sync run."
                    ),
                )
        now = datetime.now(UTC)
        cid = uuid.UUID(checkpoint_id) if checkpoint_id else uuid.uuid4()
        rec = SyncCheckpointResponse(
            id=cid,
            runId=uuid.UUID(run_id),
            pipelineId=uuid.UUID(pipeline_id),
            sequenceNo=sequence_no,
            idempotencyKey=idempotency_key,
            checkpointState=checkpoint_state,  # type: ignore[arg-type]
            sourceBoundary=source_boundary,
            snapshotFingerprint=snapshot_fingerprint,
            rowsExtracted=rows_extracted,
            rowsTransformed=rows_transformed,
            rowsInserted=0,
            rowsUpdated=0,
            rowsSkipped=0,
            rowsFailed=0,
            writeOutcome=write_outcome,  # type: ignore[arg-type]
            idempotencyStrategy=idempotency_strategy,
            retryCount=0,
            errorCode=None,
            errorMessage=None,
            recoveryMetadata=recovery_metadata or {},
            committedAt=now if checkpoint_state == "committed" else None,
            createdAt=now,
            updatedAt=now,
        )
        self.checkpoints[str(cid)] = rec
        return rec

    async def reopen_for_replay(
        self,
        checkpoint_id: str,
        *,
        rows_extracted: int,
        rows_transformed: int,
        recovery_metadata: dict[str, Any] | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse | None:
        del conn, expected_claim_id
        cur = self.checkpoints.get(checkpoint_id)
        if cur is None:
            return None
        meta = dict(cur.recoveryMetadata)
        if recovery_metadata:
            meta.update(recovery_metadata)
        upd = cur.model_copy(
            update={
                "checkpointState": "processing",
                "writeOutcome": "in_flight",
                "rowsExtracted": rows_extracted,
                "rowsTransformed": rows_transformed,
                "retryCount": cur.retryCount + 1,
                "errorCode": None,
                "errorMessage": None,
                "recoveryMetadata": meta,
                "updatedAt": datetime.now(UTC),
            }
        )
        self.checkpoints[checkpoint_id] = upd
        return upd

    async def mark_committed(
        self,
        checkpoint_id: str,
        *,
        rows_inserted: int,
        rows_updated: int,
        rows_skipped: int,
        recovery_metadata: dict[str, Any] | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse | None:
        del conn, expected_claim_id
        cur = self.checkpoints.get(checkpoint_id)
        if cur is None:
            return None
        now = datetime.now(UTC)
        meta = dict(cur.recoveryMetadata)
        if recovery_metadata:
            meta.update(recovery_metadata)
        upd = cur.model_copy(
            update={
                "checkpointState": "committed",
                "writeOutcome": "committed",
                "rowsInserted": rows_inserted,
                "rowsUpdated": rows_updated,
                "rowsSkipped": rows_skipped,
                "rowsFailed": 0,
                "errorCode": None,
                "errorMessage": None,
                "recoveryMetadata": meta,
                "committedAt": cur.committedAt or now,
                "updatedAt": now,
            }
        )
        self.checkpoints[checkpoint_id] = upd
        return upd

    async def mark_state(
        self,
        checkpoint_id: str,
        *,
        checkpoint_state: str,
        write_outcome: str,
        rows_failed: int = 0,
        error_code: str | None = None,
        error_message: str | None = None,
        recovery_metadata: dict[str, Any] | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse | None:
        del conn, expected_claim_id
        cur = self.checkpoints.get(checkpoint_id)
        if cur is None:
            return None
        meta = dict(cur.recoveryMetadata)
        if recovery_metadata:
            meta.update(recovery_metadata)
        upd = cur.model_copy(
            update={
                "checkpointState": checkpoint_state,  # type: ignore[arg-type]
                "writeOutcome": write_outcome,  # type: ignore[arg-type]
                "rowsFailed": rows_failed,
                "errorCode": error_code,
                "errorMessage": error_message,
                "recoveryMetadata": meta,
                "updatedAt": datetime.now(UTC),
            }
        )
        self.checkpoints[checkpoint_id] = upd
        return upd

    async def promote_processing_to_ambiguous(
        self,
        run_id: str,
        *,
        error_code: str = "AMBIGUOUS_WRITE_OUTCOME",
        error_message: str = (
            "Worker terminated while destination batch write was in flight; outcome is unverified."
        ),
        conn: Any | None = None,
    ) -> list[SyncCheckpointResponse]:
        del conn
        promoted: list[SyncCheckpointResponse] = []
        now = datetime.now(UTC)
        for cid, cur in sorted(self.checkpoints.items(), key=lambda kv: kv[1].sequenceNo):
            if str(cur.runId) == run_id and cur.checkpointState == "processing":
                upd = cur.model_copy(
                    update={
                        "checkpointState": "ambiguous",
                        "writeOutcome": "ambiguous",
                        "errorCode": error_code,
                        "errorMessage": error_message,
                        "updatedAt": now,
                    }
                )
                self.checkpoints[cid] = upd
                promoted.append(upd)
        return promoted

    async def list_by_run(
        self,
        run_id: str,
        *,
        limit: int = 200,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncCheckpointResponse], int]:
        del conn
        items = [c for c in self.checkpoints.values() if str(c.runId) == run_id]
        items.sort(key=lambda c: c.sequenceNo)
        return items[offset : offset + limit], len(items)

    async def get_all_by_run(
        self, run_id: str, *, conn: Any | None = None
    ) -> list[SyncCheckpointResponse]:
        items, _ = await self.list_by_run(run_id, limit=10000, offset=0, conn=conn)
        return items

    async def get_state_counts(
        self, run_id: str, *, conn: Any | None = None
    ) -> SyncCheckpointStateCounts:
        items = await self.get_all_by_run(run_id, conn=conn)
        counts = SyncCheckpointStateCounts()
        for item in items:
            if item.checkpointState == "committed":
                counts.committed += 1
            elif item.checkpointState == "pending":
                counts.pending += 1
            elif item.checkpointState == "processing":
                counts.processing += 1
            elif item.checkpointState == "retry_pending":
                counts.retryPending += 1
            elif item.checkpointState == "failed":
                counts.failed += 1
            elif item.checkpointState == "ambiguous":
                counts.ambiguous += 1
        return counts


class _InMemoryCursorRepo:
    def __init__(self) -> None:
        self.records: dict[str, PipelineCursorRecord] = {}
        self.fail_commit_once = False

    async def get_by_pipeline_id(self, pipeline_id: str, **_kw: Any) -> PipelineCursorRecord | None:
        return self.records.get(pipeline_id)

    async def get_by_pipeline_ids(
        self, pipeline_ids: list[str], **_kw: Any
    ) -> dict[str, PipelineCursorRecord]:
        return {pid: self.records[pid] for pid in pipeline_ids if pid in self.records}

    async def commit_cursor(
        self,
        *,
        pipeline_id: str,
        cursor_field_path: str,
        cursor_strategy: Any,
        cursor_canonical_type: str,
        last_committed_cursor: str,
        cursor_config_fingerprint: str,
        pipeline_version: int,
        run_id: str,
        expected_state_version: int | None = None,
    ) -> PipelineCursorRecord:
        if self.fail_commit_once:
            self.fail_commit_once = False
            raise DatabaseConflictError(
                "Simulated cursor commit conflict.",
                error_code="STALE_CURSOR_ADVANCEMENT",
            )
        now = datetime.now(UTC)
        existing = self.records.get(pipeline_id)
        next_ver = 1 if existing is None else existing.state_version + 1
        if existing is not None and expected_state_version is not None:
            if existing.state_version != expected_state_version:
                raise DatabaseConflictError(
                    "Stale cursor version.",
                    error_code="STALE_CURSOR_ADVANCEMENT",
                )
        rec = PipelineCursorRecord(
            pipeline_id=pipeline_id,
            cursor_field_path=cursor_field_path,
            cursor_strategy=cursor_strategy,
            cursor_canonical_type=cursor_canonical_type,
            last_committed_cursor=last_committed_cursor,
            cursor_config_fingerprint=cursor_config_fingerprint,
            pipeline_version=pipeline_version,
            state_version=next_ver,
            last_run_id=run_id,
            reset_count=existing.reset_count if existing is not None else 0,
            last_reset_at=existing.last_reset_at if existing is not None else None,
            last_committed_at=now,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
        )
        self.records[pipeline_id] = rec
        return rec

    async def reset_cursor(
        self,
        *,
        pipeline_id: str,
        cursor_field_path: str,
        cursor_strategy: Any,
        cursor_canonical_type: str,
        cursor_config_fingerprint: str,
        pipeline_version: int,
    ) -> PipelineCursorRecord | None:
        existing = self.records.get(pipeline_id)
        if existing is None:
            return None
        now = datetime.now(UTC)
        rec = PipelineCursorRecord(
            pipeline_id=pipeline_id,
            cursor_field_path=cursor_field_path,
            cursor_strategy=cursor_strategy,
            cursor_canonical_type=cursor_canonical_type,
            last_committed_cursor=None,
            cursor_config_fingerprint=cursor_config_fingerprint,
            pipeline_version=pipeline_version,
            state_version=existing.state_version + 1,
            last_run_id=None,
            reset_count=existing.reset_count + 1,
            last_reset_at=now,
            last_committed_at=existing.last_committed_at,
            created_at=existing.created_at,
            updated_at=now,
        )
        self.records[pipeline_id] = rec
        return rec


class _InMemoryCredRepo:
    def __init__(self, creds: dict[str, EncryptedCredential]) -> None:
        self._creds = creds

    async def get_by_connection_id(self, connection_id: str) -> Any:
        enc = self._creds.get(connection_id)
        if enc is None:
            return None
        return type("StoredCred", (), {"encrypted": enc})()


class _InMemoryExecutionLogRepo:
    def __init__(self, run_repo: _InMemorySyncRunRepo) -> None:
        self._run_repo = run_repo
        self.logs: list[SyncExecutionLogResponse] = []

    async def get_max_sequence(self, run_id: str, *, conn: Any | None = None) -> int:
        del conn
        seqs = [entry.sequenceNo for entry in self.logs if str(entry.runId) == run_id]
        return max(seqs) if seqs else 0

    async def append_logs(
        self,
        entries: list[dict[str, Any]],
        *,
        conn: Any | None = None,
    ) -> int:
        del conn
        existing = {(str(e.runId), e.sequenceNo) for e in self.logs}
        added = 0
        for raw in entries:
            key = (str(raw["run_id"]), int(raw["sequence_no"]))
            if key in existing:
                continue
            existing.add(key)
            now = datetime.now(UTC)
            self.logs.append(
                SyncExecutionLogResponse(
                    id=uuid.UUID(str(raw["id"])),
                    runId=uuid.UUID(str(raw["run_id"])),
                    pipelineId=uuid.UUID(str(raw["pipeline_id"])),
                    sequenceNo=int(raw["sequence_no"]),
                    severity=raw["severity"],
                    eventCode=str(raw["event_code"]),
                    phase=raw.get("phase"),
                    message=str(raw["message"]),
                    context=dict(raw.get("context") or {}),
                    eventAt=raw["event_at"],
                    createdAt=now,
                )
            )
            added += 1
        return added

    async def list_by_run(
        self,
        run_id: str,
        *,
        severity: str | None = None,
        event_code: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        limit: int = 100,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncExecutionLogResponse], int]:
        del conn
        items = [e for e in self.logs if str(e.runId) == run_id]
        if severity is not None:
            items = [e for e in items if e.severity == severity]
        if event_code is not None and event_code.strip():
            items = [e for e in items if e.eventCode == event_code.strip()]
        if start_at is not None:
            items = [e for e in items if e.eventAt >= start_at]
        if end_at is not None:
            items = [e for e in items if e.eventAt <= end_at]
        if search_query is not None and search_query.strip():
            needle = search_query.strip().lower()
            items = [
                e for e in items if needle in e.message.lower() or needle in e.eventCode.lower()
            ]
        items.sort(key=lambda e: (e.eventAt, e.sequenceNo))
        total = len(items)
        return items[offset : offset + limit], total

    async def cleanup_expired_logs(
        self,
        *,
        cutoff_timestamp: datetime,
        dry_run: bool = False,
        batch_limit: int = 5000,
        conn: Any | None = None,
    ) -> tuple[int, int, int]:
        del conn
        active_statuses = {"pending", "running", "retrying", "recovering"}
        protected_run_ids: set[str] = set()
        eligible_ids: list[str] = []
        for entry in sorted(self.logs, key=lambda e: (e.eventAt, str(e.id))):
            if entry.eventAt >= cutoff_timestamp:
                continue
            run = self._run_repo.runs.get(str(entry.runId))
            if run is not None and run.status in active_statuses:
                protected_run_ids.add(str(entry.runId))
            else:
                eligible_ids.append(str(entry.id))
        deleted = 0
        if not dry_run and eligible_ids:
            victim_set = set(eligible_ids[: max(1, batch_limit)])
            self.logs = [e for e in self.logs if str(e.id) not in victim_set]
            deleted = len(victim_set)
        return len(eligible_ids), deleted, len(protected_run_ids)


class _InMemoryMonitoringRepo:
    def __init__(self, run_repo: _InMemorySyncRunRepo, pipe_repo: Any) -> None:
        self._run_repo = run_repo
        self._pipe_repo = pipe_repo

    def _filter_runs(
        self,
        *,
        pipeline_id: str | None = None,
        status_filter: str | None = None,
        connector_type: str | None = None,
        sync_mode: str | None = None,
        trigger_type: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        window_hours: int | None = None,
    ) -> list[SyncRunResponse]:
        items = list(self._run_repo.runs.values())
        if window_hours is not None:
            cutoff = datetime.now(UTC) - timedelta(hours=window_hours)
            items = [r for r in items if r.createdAt >= cutoff]
        if pipeline_id is not None:
            items = [r for r in items if str(r.pipelineId) == pipeline_id]
        if status_filter is not None:
            items = [r for r in items if r.status == status_filter]
        if connector_type is not None and connector_type.strip():
            ct = connector_type.strip()
            items = [
                r for r in items if r.sourceConnectorType == ct or r.destinationConnectorType == ct
            ]
        if sync_mode is not None:
            items = [r for r in items if r.syncMode == sync_mode]
        if trigger_type is not None:
            items = [r for r in items if r.triggerType == trigger_type]
        if start_at is not None:
            items = [r for r in items if r.createdAt >= start_at]
        if end_at is not None:
            items = [r for r in items if r.createdAt <= end_at]
        if search_query is not None and search_query.strip():
            q = search_query.strip().lower()
            filtered: list[SyncRunResponse] = []
            for r in items:
                pipe = self._pipe_repo._rows.get(str(r.pipelineId))
                pname = pipe.name.lower() if pipe is not None else (r.pipelineName or "").lower()
                err_code = r.error.code.lower() if r.error else ""
                if (
                    q in pname
                    or q in r.sourceObjectKey.lower()
                    or q in r.destinationObjectKey.lower()
                    or q in err_code
                ):
                    filtered.append(r)
            items = filtered
        return items

    async def list_global_runs(
        self,
        *,
        pipeline_id: str | None = None,
        status_filter: SyncRunStatus | None = None,
        connector_type: str | None = None,
        sync_mode: Any = None,
        trigger_type: Any = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncRunResponse], int]:
        del conn
        items = self._filter_runs(
            pipeline_id=pipeline_id,
            status_filter=status_filter,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
            start_at=start_at,
            end_at=end_at,
            search_query=search_query,
        )
        reverse = sort_order != "asc"
        if sort_by == "duration_ms":
            items.sort(
                key=lambda r: (r.durationMs if r.durationMs is not None else -1, str(r.id)),
                reverse=reverse,
            )
        elif sort_by == "started_at":
            items.sort(key=lambda r: (r.startedAt or r.createdAt, str(r.id)), reverse=reverse)
        else:
            items.sort(key=lambda r: (r.createdAt, str(r.id)), reverse=reverse)
        total = len(items)
        return items[offset : offset + limit], total

    async def get_aggregated_metrics(
        self,
        *,
        window_hours: int = 168,
        pipeline_id: str | None = None,
        connector_type: str | None = None,
        sync_mode: Any = None,
        trigger_type: Any = None,
        conn: Any | None = None,
    ) -> dict[str, Any]:
        del conn
        items = self._filter_runs(
            pipeline_id=pipeline_id,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
            window_hours=window_hours,
        )
        counts = StatusCountBreakdown(
            total=len(items),
            pending=sum(1 for r in items if r.status == "pending"),
            running=sum(1 for r in items if r.status == "running"),
            retrying=sum(1 for r in items if r.status == "retrying"),
            recovering=sum(1 for r in items if r.status == "recovering"),
            completed=sum(1 for r in items if r.status == "completed"),
            failed=sum(1 for r in items if r.status == "failed"),
            cancelled=sum(1 for r in items if r.status == "cancelled"),
            interventionRequired=sum(1 for r in items if r.status == "intervention_required"),
        )
        settled = counts.completed + counts.failed + counts.cancelled + counts.interventionRequired
        success_rate = round(100.0 * counts.completed / settled, 2) if settled else None
        failure_rate = (
            round(100.0 * (counts.failed + counts.interventionRequired) / settled, 2)
            if settled
            else None
        )
        durations = sorted(r.durationMs for r in items if r.durationMs is not None)
        avg_dur = round(sum(durations) / len(durations), 2) if durations else None
        p50 = float(durations[len(durations) // 2]) if durations else None
        p95 = float(durations[int((len(durations) - 1) * 0.95)]) if durations else None
        tot_ext = sum(r.counters.rowsExtracted for r in items)
        tot_comm = sum(
            r.counters.rowsInserted + r.counters.rowsUpdated + r.counters.rowsSkipped for r in items
        )
        tot_fail = sum(r.counters.rowsFailed for r in items)
        tot_dur_ms = sum(
            r.durationMs for r in items if r.durationMs is not None and r.durationMs > 0
        )
        throughput = round(tot_ext / (tot_dur_ms / 1000.0), 2) if tot_dur_ms > 0 and items else None

        buckets_map: dict[datetime, list[SyncRunResponse]] = {}
        for r in items:
            b = r.createdAt.replace(minute=0 if window_hours <= 48 else 0, second=0, microsecond=0)
            if window_hours > 48:
                b = b.replace(hour=0)
            buckets_map.setdefault(b, []).append(r)
        trend = [
            MonitoringTrendBucket(
                bucketStart=b,
                totalRuns=len(rs),
                completedRuns=sum(1 for r in rs if r.status == "completed"),
                failedRuns=sum(1 for r in rs if r.status in ("failed", "intervention_required")),
                cancelledRuns=sum(1 for r in rs if r.status == "cancelled"),
                rowsProcessed=sum(
                    r.counters.rowsInserted + r.counters.rowsUpdated + r.counters.rowsSkipped
                    for r in rs
                ),
                avgDurationMs=(
                    round(
                        sum(r.durationMs for r in rs if r.durationMs is not None)
                        / len([r for r in rs if r.durationMs is not None]),
                        2,
                    )
                    if any(r.durationMs is not None for r in rs)
                    else None
                ),
            )
            for b, rs in sorted(buckets_map.items())
        ]

        connectors: list[ConnectorMetricsBreakdown] = []
        if pipeline_id is None:
            pair_map: dict[tuple[Any, Any], list[SyncRunResponse]] = {}
            for r in items:
                pair_map.setdefault((r.sourceConnectorType, r.destinationConnectorType), []).append(
                    r
                )
            for (src_t, dst_t), rs in pair_map.items():
                connectors.append(
                    ConnectorMetricsBreakdown(
                        sourceConnectorType=src_t,
                        destinationConnectorType=dst_t,
                        totalRuns=len(rs),
                        completedRuns=sum(1 for r in rs if r.status == "completed"),
                        failedRuns=sum(
                            1 for r in rs if r.status in ("failed", "intervention_required")
                        ),
                        rowsProcessed=sum(
                            r.counters.rowsInserted
                            + r.counters.rowsUpdated
                            + r.counters.rowsSkipped
                            for r in rs
                        ),
                    )
                )

        completed_times = [r.finishedAt for r in items if r.status == "completed" and r.finishedAt]
        delays = [r.dispatchDelayMs for r in items if r.dispatchDelayMs is not None]
        return {
            "statusCounts": counts,
            "scheduledRuns": sum(1 for r in items if r.triggerType == "scheduled"),
            "manualRuns": sum(1 for r in items if r.triggerType == "manual"),
            "avgDispatchDelayMs": round(sum(delays) / len(delays), 2) if delays else None,
            "successRatePercent": success_rate,
            "failureRatePercent": failure_rate,
            "lastRunAt": max((r.createdAt for r in items), default=None),
            "lastSuccessfulRunAt": max(completed_times, default=None),
            "avgDurationMs": avg_dur,
            "p50DurationMs": p50,
            "p95DurationMs": p95,
            "totalRowsExtracted": tot_ext,
            "totalRowsCommitted": tot_comm,
            "totalRowsFailed": tot_fail,
            "rowsPerSecond": throughput,
            "totalRetryAttempts": sum(r.retryAttempt for r in items),
            "totalRecoveries": sum(r.recoveryCount for r in items),
            "recentTrend": trend,
            "connectorBreakdown": connectors,
        }


class _FakeSlowPgExtractor:
    connector_type = "PostgreSQL"

    def __init__(
        self,
        batches: list[list[dict[str, Any]]],
        *,
        delay_per_batch: float = 0.0,
        fail_with: Exception | None = None,
        batch_provider: Any = None,
        batch_fail_fn: Any = None,
    ) -> None:
        self._batches = batches
        self._delay = delay_per_batch
        self._fail_with = fail_with
        self._batch_provider = batch_provider
        self._batch_fail_fn = batch_fail_fn
        self.recorded_contexts: list[ExtractorContext] = []

    async def extract_batches(self, ctx: ExtractorContext) -> AsyncIterator[list[dict[str, Any]]]:
        self.recorded_contexts.append(ctx)
        batches = self._batch_provider(ctx) if self._batch_provider is not None else self._batches
        for idx, batch in enumerate(batches):
            if ctx.cancel_event.is_set():
                return
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            if ctx.cancel_event.is_set():
                return
            if self._batch_fail_fn is not None:
                self._batch_fail_fn(ctx, idx)
            if self._fail_with is not None:
                raise self._fail_with
            yield batch


class _FakePgWriteSession:
    def __init__(
        self,
        written: list[dict[str, Any]],
        ctx: WriterContext,
        write_fail_fn: Any = None,
        call_counter: list[int] | None = None,
    ) -> None:
        self._written = written
        self._ctx = ctx
        self._write_fail_fn = write_fail_fn
        self._call_counter = call_counter if call_counter is not None else [0]

    async def write_batch(self, rows: list[dict[str, Any]]) -> WriteBatchResult:
        self._call_counter[0] += 1
        if self._write_fail_fn is not None:
            self._write_fail_fn(self._ctx, rows, self._call_counter[0])
        self._written.extend(rows)
        return WriteBatchResult(inserted=len(rows), updated=0, skipped=0)


class _FakePgWriter:
    connector_type = "PostgreSQL"

    def __init__(self, written: list[dict[str, Any]], write_fail_fn: Any = None) -> None:
        self._written = written
        self._write_fail_fn = write_fail_fn
        self._call_counter = [0]

    @asynccontextmanager
    async def open_session(self, ctx: WriterContext) -> AsyncIterator[_FakePgWriteSession]:
        yield _FakePgWriteSession(
            self._written,
            ctx,
            write_fail_fn=self._write_fail_fn,
            call_counter=self._call_counter,
        )


class _InMemoryScheduleRepo:
    """In-memory Task 11 schedule repository supporting offline REST and dispatch tests."""

    def __init__(self, pipe_repo: Any, run_repo: _InMemorySyncRunRepo) -> None:
        self._pipe_repo = pipe_repo
        self._run_repo = run_repo
        self.schedules: dict[str, PipelineScheduleResponse] = {}
        self.by_pipeline: dict[str, str] = {}
        self.jobs: dict[str, ScheduledExecutionJobResponse] = {}

    def _enrich_schedule(self, sched: PipelineScheduleResponse) -> PipelineScheduleResponse:
        pipe = self._pipe_repo._rows.get(str(sched.pipelineId))
        last_run = self._run_repo.runs.get(str(sched.lastRunId)) if sched.lastRunId else None
        return sched.model_copy(
            update={
                "pipelineName": pipe.name if pipe else sched.pipelineName,
                "pipelineStatus": pipe.status if pipe else sched.pipelineStatus,
                "pipelineIsEnabled": pipe.isEnabled if pipe else sched.pipelineIsEnabled,
                "lastRunStatus": last_run.status if last_run else sched.lastRunStatus,
            }
        )

    async def get_by_pipeline_id(self, pipeline_id: str) -> PipelineScheduleResponse | None:
        sid = self.by_pipeline.get(pipeline_id)
        if sid is None or sid not in self.schedules:
            return None
        return self._enrich_schedule(self.schedules[sid])

    async def get_by_id(self, schedule_id: str) -> PipelineScheduleResponse | None:
        sched = self.schedules.get(schedule_id)
        return self._enrich_schedule(sched) if sched is not None else None

    async def create_schedule(self, **kwargs: Any) -> PipelineScheduleResponse:
        pid = kwargs["pipeline_id"]
        if pid in self.by_pipeline:
            raise DatabaseConflictError("Schedule exists.", error_code="SCHEDULE_ALREADY_EXISTS")
        sid = str(uuid.uuid4())
        now = datetime.now(UTC)
        rec = PipelineScheduleResponse(
            id=uuid.UUID(sid),
            pipelineId=uuid.UUID(pid),
            scheduleType=kwargs["schedule_type"],
            intervalValue=kwargs["interval_value"],
            intervalUnit=kwargs["interval_unit"],
            cronExpression=kwargs["cron_expression"],
            timezone=kwargs["timezone_name"],
            isEnabled=kwargs["is_enabled"],
            startAt=kwargs["start_at"],
            nextRunAt=kwargs["next_run_at"],
            overlapPolicy=kwargs["overlap_policy"],
            misfirePolicy=kwargs["misfire_policy"],
            scheduleVersion=1,
            description=describe_schedule(
                schedule_type=kwargs["schedule_type"],
                interval_value=kwargs["interval_value"],
                interval_unit=kwargs["interval_unit"],
                cron_expression=kwargs["cron_expression"],
                timezone_name=kwargs["timezone_name"],
            ),
            createdAt=now,
            updatedAt=now,
        )
        self.schedules[sid] = rec
        self.by_pipeline[pid] = sid
        return self._enrich_schedule(rec)

    async def update_schedule(
        self, pipeline_id: str, **kwargs: Any
    ) -> PipelineScheduleResponse | None:
        sid = self.by_pipeline.get(pipeline_id)
        if sid is None or sid not in self.schedules:
            return None
        cur = self.schedules[sid]
        exp = kwargs.get("expected_version")
        if exp is not None and cur.scheduleVersion != exp:
            raise DatabaseConflictError("Version conflict.", error_code="SCHEDULE_VERSION_CONFLICT")
        upd = cur.model_copy(
            update={
                "scheduleType": kwargs["schedule_type"],
                "intervalValue": kwargs["interval_value"],
                "intervalUnit": kwargs["interval_unit"],
                "cronExpression": kwargs["cron_expression"],
                "timezone": kwargs["timezone_name"],
                "isEnabled": kwargs["is_enabled"],
                "startAt": kwargs["start_at"],
                "nextRunAt": kwargs["next_run_at"],
                "overlapPolicy": kwargs["overlap_policy"],
                "misfirePolicy": kwargs["misfire_policy"],
                "scheduleVersion": cur.scheduleVersion + 1,
                "description": describe_schedule(
                    schedule_type=kwargs["schedule_type"],
                    interval_value=kwargs["interval_value"],
                    interval_unit=kwargs["interval_unit"],
                    cron_expression=kwargs["cron_expression"],
                    timezone_name=kwargs["timezone_name"],
                ),
                "updatedAt": datetime.now(UTC),
            }
        )
        self.schedules[sid] = upd
        return self._enrich_schedule(upd)

    async def set_enabled(self, pipeline_id: str, **kwargs: Any) -> PipelineScheduleResponse | None:
        sid = self.by_pipeline.get(pipeline_id)
        if sid is None or sid not in self.schedules:
            return None
        cur = self.schedules[sid]
        exp = kwargs.get("expected_version")
        if exp is not None and cur.scheduleVersion != exp:
            raise DatabaseConflictError("Version conflict.", error_code="SCHEDULE_VERSION_CONFLICT")
        upd = cur.model_copy(
            update={
                "isEnabled": kwargs["enabled"],
                "nextRunAt": kwargs["next_run_at"],
                "scheduleVersion": cur.scheduleVersion + 1,
                "updatedAt": datetime.now(UTC),
            }
        )
        self.schedules[sid] = upd
        return self._enrich_schedule(upd)

    async def delete_schedule(self, pipeline_id: str) -> uuid.UUID | None:
        sid = self.by_pipeline.pop(pipeline_id, None)
        if sid is None:
            return None
        self.schedules.pop(sid, None)
        return uuid.UUID(sid)

    async def disable_by_pipeline_id(self, pipeline_id: str) -> None:
        sid = self.by_pipeline.get(pipeline_id)
        if sid is not None and sid in self.schedules:
            self.schedules[sid] = self.schedules[sid].model_copy(
                update={"isEnabled": False, "nextRunAt": None, "updatedAt": datetime.now(UTC)}
            )

    async def list_schedules(
        self,
        *,
        is_enabled: bool | None = None,
        schedule_type: str | None = None,
        pipeline_id: str | None = None,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PipelineScheduleResponse], int]:
        items = [self._enrich_schedule(s) for s in self.schedules.values()]
        if is_enabled is not None:
            items = [s for s in items if s.isEnabled is is_enabled]
        if schedule_type is not None:
            items = [s for s in items if s.scheduleType == schedule_type]
        if pipeline_id is not None:
            items = [s for s in items if str(s.pipelineId) == pipeline_id]
        if search_query and search_query.strip():
            q = search_query.strip().lower()
            items = [
                s
                for s in items
                if q in (s.pipelineName or "").lower()
                or q in s.description.lower()
                or q in s.timezone.lower()
            ]
        items.sort(key=lambda s: s.updatedAt, reverse=True)
        return items[offset : offset + limit], len(items)

    async def list_jobs(
        self,
        *,
        pipeline_id: str | None = None,
        schedule_id: str | None = None,
        job_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ScheduledExecutionJobResponse], int]:
        items = list(self.jobs.values())
        if pipeline_id is not None:
            items = [j for j in items if str(j.pipelineId) == pipeline_id]
        if schedule_id is not None:
            items = [j for j in items if str(j.scheduleId) == schedule_id]
        if job_status is not None:
            items = [j for j in items if j.jobStatus == job_status]
        items.sort(key=lambda j: j.scheduledFor, reverse=True)
        return items[offset : offset + limit], len(items)

    async def poll_and_materialize_due_schedules(
        self, *, now_utc: datetime, batch_limit: int, evaluator: Any
    ) -> list[ScheduledExecutionJobResponse]:
        created: list[ScheduledExecutionJobResponse] = []
        for sid, sched in list(self.schedules.items()):
            if not sched.isEnabled or sched.nextRunAt is None or sched.nextRunAt > now_utc:
                continue
            ev = evaluator(sched)
            last_job_id = sched.lastJobId
            for occ in ev.occurrences_to_emit:
                key = format_occurrence_key(str(sched.id), sched.scheduleVersion, occ)
                if any(j.occurrenceKey == key for j in self.jobs.values()):
                    continue
                jid = uuid.uuid4()
                pipe = self._pipe_repo._rows.get(str(sched.pipelineId))
                job = ScheduledExecutionJobResponse(
                    id=jid,
                    scheduleId=sched.id,
                    pipelineId=sched.pipelineId,
                    pipelineName=pipe.name if pipe else None,
                    scheduleVersion=sched.scheduleVersion,
                    scheduledFor=occ,
                    occurrenceKey=key,
                    jobStatus="pending",
                    attemptCount=0,
                    createdAt=now_utc,
                    updatedAt=now_utc,
                )
                self.jobs[str(jid)] = job
                created.append(job)
                last_job_id = jid
            self.schedules[sid] = sched.model_copy(
                update={
                    "nextRunAt": ev.next_run_at,
                    "lastScheduledAt": ev.last_scheduled_at,
                    "missedOccurrenceCount": sched.missedOccurrenceCount + ev.missed_count,
                    "lastJobId": last_job_id,
                    "updatedAt": now_utc,
                }
            )
            if len(created) >= batch_limit:
                break
        return created

    async def claim_pending_jobs(
        self,
        *,
        now_utc: datetime,
        limit: int,
        lease_seconds: int,
        claim_id: str | None = None,
        instance_id: str | None = None,
        max_concurrent_executions: int | None = None,
    ) -> list[tuple[ScheduledExecutionJobResponse, str]]:
        del instance_id
        effective_limit = limit
        if max_concurrent_executions is not None:
            active_runs = await self._run_repo.count_active_runs()
            reserved = sum(1 for j in self.jobs.values() if j.jobStatus == "claimed")
            effective_limit = min(
                limit, max(0, max_concurrent_executions - (active_runs + reserved))
            )
        if effective_limit <= 0:
            return []
        claimed: list[tuple[ScheduledExecutionJobResponse, str]] = []
        cid = claim_id or str(uuid.uuid4())
        for jid, job in list(self.jobs.items()):
            if job.jobStatus != "pending" or job.scheduledFor > now_utc:
                continue
            upd = job.model_copy(
                update={
                    "jobStatus": "claimed",
                    "claimId": uuid.UUID(cid),
                    "claimExpiresAt": now_utc + timedelta(seconds=lease_seconds),
                    "attemptCount": job.attemptCount + 1,
                }
            )
            self.jobs[jid] = upd
            claimed.append((upd, cid))
            if len(claimed) >= effective_limit:
                break
        return claimed

    async def renew_job_claim(
        self,
        job_id: str,
        *,
        claim_id: str,
        lease_seconds: int,
        instance_id: str | None = None,
    ) -> bool:
        del lease_seconds, instance_id
        job = self.jobs.get(job_id)
        return job is not None and job.jobStatus == "claimed" and str(job.claimId) == claim_id

    async def release_job_claim(self, job_id: str, *, claim_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.jobStatus != "claimed" or str(job.claimId) != claim_id:
            return False
        self.jobs[job_id] = job.model_copy(
            update={
                "jobStatus": "pending",
                "claimId": None,
                "claimExpiresAt": None,
                "attemptCount": max(0, job.attemptCount - 1),
            }
        )
        return True

    async def release_instance_claims(self, instance_id: str) -> dict[str, int]:
        del instance_id
        return {"reconciledDispatched": 0, "releasedPending": 0}

    async def reclaim_expired_claims(
        self, *, max_dispatch_attempts: int, force_reclaim_unexpired: bool = False
    ) -> dict[str, int]:
        return {"reconciledDispatched": 0, "resetPending": 0, "markedFailed": 0}

    async def complete_job_terminal(
        self,
        job_id: str,
        *,
        claim_id: str,
        job_status: Any,
        schedule_id: str | None,
        reason_code: str,
        reason_message: str,
        increment_skipped: bool = False,
    ) -> ScheduledExecutionJobResponse:
        job = self.jobs[job_id]
        if job.jobStatus != "claimed" or str(job.claimId) != claim_id:
            raise DatabaseConflictError("Stale claim.", error_code="STALE_JOB_CLAIM")
        now = datetime.now(UTC)
        upd = job.model_copy(
            update={
                "jobStatus": job_status,
                "reasonCode": reason_code,
                "reasonMessage": reason_message,
                "claimId": None,
                "claimExpiresAt": None,
                "completedAt": now,
                "updatedAt": now,
            }
        )
        self.jobs[job_id] = upd
        if schedule_id and schedule_id in self.schedules:
            sc = self.schedules[schedule_id]
            self.schedules[schedule_id] = sc.model_copy(
                update={
                    "lastJobId": uuid.UUID(job_id),
                    "lastJobStatus": job_status,
                    "skippedOccurrenceCount": sc.skippedOccurrenceCount
                    + (1 if increment_skipped else 0),
                }
            )
        return upd

    async def atomic_dispatch_run(
        self, **kwargs: Any
    ) -> tuple[SyncRunResponse, ScheduledExecutionJobResponse]:
        job_id = kwargs["job_id"]
        job = self.jobs[job_id]
        if job.jobStatus != "claimed" or str(job.claimId) != kwargs["claim_id"]:
            raise DatabaseConflictError("Stale claim.", error_code="STALE_JOB_CLAIM")
        blocking = await self.get_blocking_run_for_pipeline(kwargs["pipeline_id"])
        if blocking is not None:
            raise DatabaseConflictError(
                "Active run exists.", error_code="PIPELINE_RUN_ALREADY_ACTIVE"
            )
        run = await self._run_repo.create_pending_run(
            pipeline_id=kwargs["pipeline_id"],
            pipeline_version=kwargs["pipeline_version"],
            mapping_id=kwargs["mapping_id"],
            mapping_version=kwargs["mapping_version"],
            trigger_type="scheduled",
            schedule_id=kwargs["schedule_id"],
            scheduled_job_id=job_id,
            scheduled_for=kwargs["scheduled_for"],
            dispatch_delay_ms=kwargs["dispatch_delay_ms"],
            sync_mode=kwargs["sync_mode"],
            write_strategy=kwargs["write_strategy"],
            source_connection_id=kwargs["source_connection_id"],
            source_object_key=kwargs["source_object_key"],
            destination_connection_id=kwargs["destination_connection_id"],
            destination_object_key=kwargs["destination_object_key"],
            execution_snapshot=kwargs["execution_snapshot"],
            execution_metadata=kwargs["execution_metadata"],
            cursor_strategy=kwargs["cursor_strategy"],
            cursor_field_path=kwargs["cursor_field_path"],
            cursor_before=kwargs["cursor_before"],
            max_retries=kwargs["max_retries"],
            idempotency_mode=kwargs["idempotency_mode"],
        )
        now = datetime.now(UTC)
        upd_job = job.model_copy(
            update={
                "jobStatus": "dispatched",
                "syncRunId": run.id,
                "syncRunStatus": run.status,
                "dispatchedAt": now,
                "completedAt": now,
                "claimId": None,
                "claimExpiresAt": None,
            }
        )
        self.jobs[job_id] = upd_job
        sid = kwargs.get("schedule_id")
        if sid and sid in self.schedules:
            sc = self.schedules[sid]
            self.schedules[sid] = sc.model_copy(
                update={
                    "lastDispatchedAt": now,
                    "lastJobId": uuid.UUID(job_id),
                    "lastRunId": run.id,
                    "lastJobStatus": "dispatched",
                }
            )
        return run, upd_job

    async def get_blocking_run_for_pipeline(self, pipeline_id: str) -> tuple[str, str] | None:
        for r in self._run_repo.runs.values():
            if str(r.pipelineId) == pipeline_id and r.status in (
                "pending",
                "running",
                "retrying",
                "recovering",
                "intervention_required",
            ):
                return str(r.id), r.status
        return None

    async def upsert_runtime_heartbeat(self, **kwargs: Any) -> None:
        del kwargs

    async def get_scheduler_diagnostics(self) -> dict[str, Any]:
        enabled_s = [s for s in self.schedules.values() if s.isEnabled]
        next_times = [s.nextRunAt for s in enabled_s if s.nextRunAt is not None]
        return {
            "enabledScheduleCount": len(enabled_s),
            "pendingJobCount": sum(1 for j in self.jobs.values() if j.jobStatus == "pending"),
            "claimedJobCount": sum(1 for j in self.jobs.values() if j.jobStatus == "claimed"),
            "activeScheduledExecutionCount": sum(
                1
                for r in self._run_repo.runs.values()
                if r.triggerType == "scheduled"
                and r.status in ("pending", "running", "retrying", "recovering")
            ),
            "missedOccurrenceCount": sum(s.missedOccurrenceCount for s in self.schedules.values()),
            "skippedOccurrenceCount": sum(
                s.skippedOccurrenceCount for s in self.schedules.values()
            ),
            "nextScheduledExecutionAt": min(next_times) if next_times else None,
        }


def _wire_offline_execution_app(
    *,
    extractor_batches: list[list[dict[str, Any]]] | None = None,
    delay_per_batch: float = 0.0,
    fail_with: Exception | None = None,
    batch_provider: Any = None,
    batch_fail_fn: Any = None,
    write_fail_fn: Any = None,
    retry_policy: RetryPolicy | None = None,
) -> tuple[Any, dict[str, Any]]:
    app, ctx = _build_offline_app_fixture()
    enc_svc = CredentialEncryptionService.from_settings(
        _live_settings("postgresql://postgres:postgres@127.0.0.1:5432/databridge")
    )
    src_enc = enc_svc.encrypt(
        connection_id=ctx["src_conn_id"],
        connector_type="PostgreSQL",
        credentials=SqlStoredCredentials(username="etl_user", password="TopSecretPassword99!"),
    )
    dst_enc = enc_svc.encrypt(
        connection_id=ctx["dst_conn_id"],
        connector_type="PostgreSQL",
        credentials=SqlStoredCredentials(username="dst_user", password="DestPassword88!"),
    )

    pipe_repo = ctx["pipe_repo"]
    conn_repo = app.state.pipeline_service._connection_repo
    schema_repo = app.state.pipeline_service._schema_repo
    mapping_repo = app.state.pipeline_service._mapping_repo
    app.state.connection_repository = conn_repo
    run_repo = _InMemorySyncRunRepo()
    checkpoint_repo = _InMemoryCheckpointRepo()
    cursor_repo = _InMemoryCursorRepo()
    log_repo = _InMemoryExecutionLogRepo(run_repo)
    monitoring_repo = _InMemoryMonitoringRepo(run_repo, pipe_repo)
    written_rows: list[dict[str, Any]] = []
    app.state.pipeline_service._cursor_repo = cursor_repo
    app.state.pipeline_service._sync_run_repo = run_repo

    exec_svc = SyncExecutionService(
        pipeline_repo=pipe_repo,
        connection_repo=conn_repo,
        credential_repo=_InMemoryCredRepo(  # type: ignore[arg-type]
            {ctx["src_conn_id"]: src_enc, ctx["dst_conn_id"]: dst_enc}
        ),
        schema_repo=schema_repo,
        mapping_repo=mapping_repo,
        sync_run_repo=run_repo,  # type: ignore[arg-type]
        checkpoint_repo=checkpoint_repo,  # type: ignore[arg-type]
        cursor_repo=cursor_repo,  # type: ignore[arg-type]
        execution_log_repo=log_repo,  # type: ignore[arg-type]
        encryption_service=enc_svc,
        extractor_registry=ExtractorRegistry(
            {
                "PostgreSQL": _FakeSlowPgExtractor(  # type: ignore[dict-item]
                    extractor_batches
                    if extractor_batches is not None
                    else [
                        [{"id": 1, "email": "A@EXAMPLE.COM"}, {"id": 2, "email": "B@EXAMPLE.COM"}]
                    ],
                    delay_per_batch=delay_per_batch,
                    fail_with=fail_with,
                    batch_provider=batch_provider,
                    batch_fail_fn=batch_fail_fn,
                )
            }
        ),
        writer_registry=DestinationWriterRegistry(
            {"PostgreSQL": _FakePgWriter(written_rows, write_fail_fn=write_fail_fn)}  # type: ignore[dict-item]
        ),
        retry_policy=retry_policy or RetryPolicy(base_delay_seconds=0.05, max_delay_seconds=0.2),
    )
    monitoring_svc = MonitoringService(
        sync_run_repo=run_repo,  # type: ignore[arg-type]
        checkpoint_repo=checkpoint_repo,  # type: ignore[arg-type]
        log_repo=log_repo,  # type: ignore[arg-type]
        monitoring_repo=monitoring_repo,  # type: ignore[arg-type]
        pipeline_repo=pipe_repo,
        execution_service=exec_svc,
    )
    schedule_repo = _InMemoryScheduleRepo(pipe_repo, run_repo)
    app.state.pipeline_service._schedule_repo = schedule_repo
    scheduler_svc = PipelineSchedulerService(
        schedule_repo=schedule_repo,  # type: ignore[arg-type]
        pipeline_repo=pipe_repo,
        connection_repo=conn_repo,
        sync_run_repo=run_repo,  # type: ignore[arg-type]
        execution_service=exec_svc,
        scheduler_enabled=False,
    )
    app.state.sync_run_repository = run_repo
    app.state.checkpoint_repository = checkpoint_repo
    app.state.cursor_repository = cursor_repo
    app.state.execution_log_repository = log_repo
    app.state.monitoring_repository = monitoring_repo
    app.state.schedule_repository = schedule_repo
    app.state.sync_execution_service = exec_svc
    app.state.monitoring_service = monitoring_svc
    app.state.scheduler_service = scheduler_svc
    ctx["run_repo"] = run_repo
    ctx["checkpoint_repo"] = checkpoint_repo
    ctx["cursor_repo"] = cursor_repo
    ctx["log_repo"] = log_repo
    ctx["monitoring_repo"] = monitoring_repo
    ctx["schedule_repo"] = schedule_repo
    ctx["scheduler_service"] = scheduler_svc
    ctx["written_rows"] = written_rows
    ctx["app_conn_repo"] = app.state.connection_repository
    from tests.auth_helpers import override_actor

    return override_actor(app), ctx


def _make_pg_connection(conn_repo: Any, conn_id: str, name: str) -> None:
    from app.repositories.connections import ConnectionRecord

    now_iso = datetime.now(UTC).isoformat()
    conn_repo._records[conn_id] = ConnectionRecord(
        id=conn_id,
        name=name,
        connector_type="PostgreSQL",
        description=None,
        endpoint="postgresql://127.0.0.1:5432/postgres",
        config=SqlPersistentConfig(host="127.0.0.1", port=5432, database="postgres").model_dump(),
        auth_configured=True,
        status="Connected",
        last_tested_at=now_iso,
        last_test_status="connected",
        last_error_message=None,
        last_successful_sync=None,
        sync_frequency=None,
        created_at=now_iso,
        updated_at=now_iso,
    )


def test_offline_runs_api_lifecycle_validation_redaction_cancellation_and_recovery() -> None:
    # Override dst connection in offline fixture from MySQL -> PostgreSQL for executable test
    app, ctx = _wire_offline_execution_app()
    _make_pg_connection(app.state.connection_repository, ctx["dst_conn_id"], "PG DW")

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. Transform catalog
        tf_resp = client.get("/api/v1/runs/transforms")
        assert tf_resp.status_code == 200
        tf_names = {item["presetName"] for item in tf_resp.json()["items"]}
        assert "trim" in tf_names and "lowercase_trim" in tf_names

        # 2. Invalid UUID
        assert client.get("/api/v1/runs/not-a-uuid").status_code == 404
        assert client.post("/api/v1/pipelines/not-a-uuid/runs", json={}).status_code == 404

        # 3. Create draft pipeline (not yet ready -> blocked with 409 PIPELINE_NOT_READY)
        p_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline Sync Pipe",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 500, "batchTimeoutSeconds": 30.0, "maxRetries": 0},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"], "conflictBehavior": "fail"},
            },
        )
        assert p_resp.status_code == 201
        pipe_id = p_resp.json()["id"]

        blocked_draft = client.post(f"/api/v1/pipelines/{pipe_id}/runs", json={})
        assert blocked_draft.status_code == 409
        assert blocked_draft.json()["errorCode"] == "PIPELINE_NOT_READY"

        # 4. Validate -> becomes ready
        val_resp = client.post(f"/api/v1/pipelines/{pipe_id}/validate", json={})
        assert val_resp.status_code == 200
        assert val_resp.json()["status"] == "ready"

        # 5. Disable -> blocked with 409 PIPELINE_DISABLED
        client.post(f"/api/v1/pipelines/{pipe_id}/disable", json={})
        blocked_disabled = client.post(f"/api/v1/pipelines/{pipe_id}/runs", json={})
        assert blocked_disabled.status_code == 409
        assert blocked_disabled.json()["errorCode"] == "PIPELINE_DISABLED"

        # Re-enable + validate -> ready
        client.post(f"/api/v1/pipelines/{pipe_id}/enable", json={})
        client.post(f"/api/v1/pipelines/{pipe_id}/validate", json={})

        # 6. Execute synchronously (`waitForCompletion: true`) -> succeeds
        run_resp = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"expectedVersion": 3, "waitForCompletion": True},
        )
        assert run_resp.status_code == 202
        run_body = run_resp.json()
        assert run_body["status"] == "completed"
        assert run_body["counters"]["rowsExtracted"] == 2
        assert run_body["counters"]["rowsInserted"] == 2
        assert len(ctx["written_rows"]) == 2
        # Verify credential secrecy in snapshot
        snap_text = json.dumps(run_body)
        assert "TopSecretPassword99!" not in snap_text
        assert "DestPassword88!" not in snap_text

        # 7. Attempt cancel on already-completed run -> 409 RUN_ALREADY_TERMINAL
        cancel_term = client.post(f"/api/v1/runs/{run_body['id']}/cancel", json={})
        assert cancel_term.status_code == 409
        assert cancel_term.json()["errorCode"] == "RUN_ALREADY_TERMINAL"

        # 8. List runs by pipeline
        list_resp = client.get(f"/api/v1/pipelines/{pipe_id}/runs")
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1

        # 9. Incremental PG->PG pipeline executes & advances cursor (Task 08)
        inc_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Inc Pipe",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "incremental",
                "syncConfig": {
                    "batchSize": 100,
                    "batchTimeoutSeconds": 10.0,
                    "cursorFieldPath": "id",
                    "cursorStrategy": "monotonic_id",
                },
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        )
        inc_id = inc_resp.json()["id"]
        client.post(f"/api/v1/pipelines/{inc_id}/validate", json={})
        inc_run = client.post(
            f"/api/v1/pipelines/{inc_id}/runs",
            json={"waitForCompletion": True},
        )
        assert inc_run.status_code == 202
        inc_body = inc_run.json()
        assert inc_body["syncMode"] == "incremental"
        assert inc_body["status"] == "completed"
        assert inc_body["cursorBefore"] is None
        assert inc_body["cursorAfter"] == "2"
        assert inc_body["cursorAdvanced"] is True

        # 10. Archive -> 409 ARCHIVED_PIPELINE
        client.post(f"/api/v1/pipelines/{pipe_id}/archive", json={})
        arch_run = client.post(f"/api/v1/pipelines/{pipe_id}/runs", json={})
        assert arch_run.status_code == 409
        assert arch_run.json()["errorCode"] == "ARCHIVED_PIPELINE"


def test_offline_connector_execution_unsupported_for_mysql_and_secret_redaction_and_cancel() -> (
    None
):
    # Default _build_offline_app_fixture uses MySQL as destination -> executionImplemented=False
    app, ctx = _wire_offline_execution_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        p = client.post(
            "/api/v1/pipelines",
            json={
                "name": "MySQL Unverified Pipe",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 100, "batchTimeoutSeconds": 10.0},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        ).json()
        client.post(f"/api/v1/pipelines/{p['id']}/validate", json={})
        res = client.post(f"/api/v1/pipelines/{p['id']}/runs", json={})
        assert res.status_code == 422
        assert res.json()["errorCode"] == "CONNECTOR_EXECUTION_UNSUPPORTED"

    # Now verify secret redaction on extractor exception containing DB credentials
    fail_app, fail_ctx = _wire_offline_execution_app(
        fail_with=RuntimeError(
            "FATAL: password authentication failed for user etl_user "
            "with secret TopSecretPassword99! on postgresql://etl_user:TopSecretPassword99!@db:5432/app"
        )
    )
    _make_pg_connection(fail_app.state.connection_repository, fail_ctx["dst_conn_id"], "PG DW")
    with TestClient(fail_app, raise_server_exceptions=False) as client:
        p = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Fail Redaction Pipe",
                "sourceConnectionId": fail_ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": fail_ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": fail_ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 100, "batchTimeoutSeconds": 10.0},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        ).json()
        client.post(f"/api/v1/pipelines/{p['id']}/validate", json={})
        run_res = client.post(
            f"/api/v1/pipelines/{p['id']}/runs",
            json={"waitForCompletion": True},
        )
        assert run_res.status_code == 202
        body = run_res.json()
        assert body["status"] == "failed"
        assert "TopSecretPassword99!" not in json.dumps(body)
        assert "etl_user" not in json.dumps(body)

    # Now verify cooperative cancel on slow batched extractor + concurrency conflict + recovery
    slow_app, slow_ctx = _wire_offline_execution_app(
        extractor_batches=[
            [{"id": 1, "email": "a@example.com"}],
            [{"id": 2, "email": "b@example.com"}],
            [{"id": 3, "email": "c@example.com"}],
        ],
        delay_per_batch=0.15,
    )
    _make_pg_connection(slow_app.state.connection_repository, slow_ctx["dst_conn_id"], "PG DW")
    with TestClient(slow_app, raise_server_exceptions=False) as client:
        p = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Slow Cancel Pipe",
                "sourceConnectionId": slow_ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": slow_ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": slow_ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 1, "batchTimeoutSeconds": 10.0},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        ).json()
        client.post(f"/api/v1/pipelines/{p['id']}/validate", json={})
        trig = client.post(f"/api/v1/pipelines/{p['id']}/runs", json={})
        assert trig.status_code == 202
        rid = trig.json()["id"]

        # Immediate second trigger while active -> 409 PIPELINE_RUN_ALREADY_ACTIVE
        dup = client.post(f"/api/v1/pipelines/{p['id']}/runs", json={})
        assert dup.status_code == 409
        assert dup.json()["errorCode"] == "PIPELINE_RUN_ALREADY_ACTIVE"

        # Request cooperative cancel
        c_res = client.post(f"/api/v1/runs/{rid}/cancel", json={"reason": "operator stop"})
        assert c_res.status_code == 202

        deadline = time.monotonic() + 3.0
        final_status = None
        while time.monotonic() < deadline:
            r_get = client.get(f"/api/v1/runs/{rid}").json()
            if r_get["status"] in ("cancelled", "completed", "failed"):
                final_status = r_get["status"]
                break
            time.sleep(0.05)
        assert final_status == "cancelled"

        # Simulate orphaned pending run startup recovery
        async def _check_recovery() -> None:
            orphaned = await slow_ctx["run_repo"].create_pending_run(
                pipeline_id=p["id"],
                pipeline_version=2,
                mapping_id=slow_ctx["map_id"],
                mapping_version=1,
                write_strategy="upsert",
                source_connection_id=slow_ctx["src_conn_id"],
                source_object_key="public.customers",
                destination_connection_id=slow_ctx["dst_conn_id"],
                destination_object_key="dw.customers",
                execution_snapshot={"sourceConnectorType": "PostgreSQL"},
            )
            recovered = await slow_app.state.sync_execution_service.recover_interrupted_runs()
            assert recovered >= 1
            reloaded = await slow_ctx["run_repo"].get_by_id(str(orphaned.id))
            assert reloaded is not None and reloaded.status == "failed"
            assert reloaded.error is not None and reloaded.error.code == "PROCESS_INTERRUPTED"

        asyncio.run(_check_recovery())


def _live_settings(db_url: str) -> Settings:
    return Settings(
        database_url=db_url,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
    )


def _apply_all_migrations(db_url: str) -> None:
    async def _run() -> None:
        settings = _live_settings(db_url)
        mgr = DatabaseManager(settings)
        await mgr.startup()
        try:
            runner = MigrationRunner(mgr)
            await runner.apply_pending()
        finally:
            await mgr.shutdown()

    asyncio.run(_run())


def _parse_pg_connection_payload(db_url: str, name: str) -> dict[str, Any]:
    parsed = urlsplit(db_url)
    return {
        "name": name,
        "connectorType": "PostgreSQL",
        "config": {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 5432,
            "database": parsed.path.lstrip("/") or "postgres",
        },
        "credentials": {
            "username": parsed.username or "postgres",
            "password": parsed.password or "",
        },
    }


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_full_execution_lifecycle_and_concurrency() -> None:
    _apply_all_migrations(_TEST_DB_URL)
    tag = uuid.uuid4().hex[:8]
    src_schema = f"exec_src_{tag}"
    dst_schema = f"exec_dst_{tag}"

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{src_schema}"')
            cur.execute(f'CREATE SCHEMA "{dst_schema}"')
            cur.execute(
                f"""
                CREATE TABLE "{src_schema}"."customers" (
                    id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    balance TEXT NOT NULL,
                    note TEXT NULL
                )
                """
            )
            cur.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (id, full_name, email, balance, note) VALUES "
                    "(1, '  Alice Smith ', '  ALICE@Example.COM ', '120.50', NULL), "
                    "(2, 'Bob Jones  ', 'BOB@Example.COM', '45.00', 'vip'), "
                    "(3, '  Carol Lee', 'Carol@Example.COM', '0.00', NULL), "
                    "(4, 'Dave Kim', 'DAVE@EXAMPLE.COM', '310.25', 'priority'), "
                    "(5, 'Eve Patel', 'eve@example.com', '89.10', NULL)"
                ).format(tbl=sql.Identifier(src_schema, "customers"))
            )
            cur.execute(
                sql.SQL(
                    "CREATE TABLE {tbl} ("
                    "id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, email TEXT NOT NULL, "
                    "balance NUMERIC NOT NULL, note TEXT NOT NULL, source_system TEXT NOT NULL)"
                ).format(tbl=sql.Identifier(dst_schema, "customers_target"))
            )
            # Empty source table test
            cur.execute(
                sql.SQL("CREATE TABLE {tbl} (id INTEGER PRIMARY KEY, label TEXT NOT NULL)").format(
                    tbl=sql.Identifier(src_schema, "empty_items")
                )
            )
            cur.execute(
                sql.SQL("CREATE TABLE {tbl} (id INTEGER PRIMARY KEY, label TEXT NOT NULL)").format(
                    tbl=sql.Identifier(dst_schema, "empty_target")
                )
            )

    app = create_app(settings=_live_settings(_TEST_DB_URL))
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG Src {tag}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG Dst {tag}"),
            ).json()

            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [src_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [dst_schema]}},
                ).status_code
                == 200
            )

            # 1. Mapping with direct, constant, and transforms
            mapping = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Customers Live Map {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.customers",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.customers_target",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "full_name",
                            "destinationFieldPath": "full_name",
                            "transformRef": {"presetName": "trim", "params": {}},
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "email",
                            "destinationFieldPath": "email",
                            "transformRef": {"presetName": "lowercase_trim", "params": {}},
                            "ordinalPosition": 3,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "balance",
                            "destinationFieldPath": "balance",
                            "transformRef": {"presetName": "to_number", "params": {}},
                            "ordinalPosition": 4,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "note",
                            "destinationFieldPath": "note",
                            "transformRef": {
                                "presetName": "default_if_null",
                                "params": {"default": "standard"},
                            },
                            "ordinalPosition": 5,
                        },
                        {
                            "mappingType": "constant",
                            "destinationFieldPath": "source_system",
                            "constantValue": "crm_live",
                            "ordinalPosition": 6,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{mapping['id']}/validate").status_code == 200

            # 2. Upsert pipeline with batchSize=2 (5 rows -> 3 batches)
            pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PG Upsert Pipe {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.customers",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.customers_target",
                    "mappingId": mapping["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 2, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{pipe['id']}/validate", json={}).json()["status"]
                == "ready"
            )

            # First run: inserts 5 rows across 3 batches
            r1 = client.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r1["status"] == "completed"
            assert r1["counters"]["rowsExtracted"] == 5
            assert r1["counters"]["rowsTransformed"] == 5
            assert r1["counters"]["rowsInserted"] == 5
            assert r1["counters"]["rowsUpdated"] == 0
            assert r1["counters"]["batchesCompleted"] == 3

            with psycopg.connect(_TEST_DB_URL) as conn:
                rows = conn.execute(
                    sql.SQL(
                        "SELECT id, full_name, email, balance, note, source_system "
                        "FROM {tbl} ORDER BY id"
                    ).format(tbl=sql.Identifier(dst_schema, "customers_target"))
                ).fetchall()
            assert len(rows) == 5
            assert rows[0][1] == "Alice Smith"
            assert rows[0][2] == "alice@example.com"
            assert float(rows[0][3]) == 120.5
            assert rows[0][4] == "standard"
            assert rows[0][5] == "crm_live"

            # Second run after modifying 1 row & adding 1 row -> exact insert/update split!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "UPDATE {tbl} SET full_name = '  Alice Updated ' WHERE id = 1; "
                        "INSERT INTO {tbl} (id, full_name, email, balance, note) "
                        "VALUES (6, 'Frank Zero', 'FRANK@EXAMPLE.COM', '15.0', NULL)"
                    ).format(tbl=sql.Identifier(src_schema, "customers"))
                )
            r2 = client.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r2["status"] == "completed"
            assert r2["counters"]["rowsExtracted"] == 6
            assert r2["counters"]["rowsInserted"] == 1
            assert r2["counters"]["rowsUpdated"] == 5

            # 3. Insert-only SKIP vs FAIL behavior
            ins_pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PG Insert Pipe {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.customers",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.customers_target",
                    "mappingId": mapping["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 10, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "skip", "commitPerBatch": True},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{ins_pipe['id']}/validate", json={})

            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {tbl} (id, full_name, email, balance, note) "
                        "VALUES (7, 'Grace New', 'grace@example.com', '200.0', 'new')"
                    ).format(tbl=sql.Identifier(src_schema, "customers"))
                )
            r_skip = client.post(
                f"/api/v1/pipelines/{ins_pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_skip["status"] == "completed"
            assert r_skip["counters"]["rowsExtracted"] == 7
            assert r_skip["counters"]["rowsInserted"] == 1
            assert r_skip["counters"]["rowsSkipped"] == 6

            # Switch to insert_only fail -> fails deterministically with DESTINATION_CONFLICT
            client.put(
                f"/api/v1/pipelines/{ins_pipe['id']}",
                json={"writeConfig": {"conflictBehavior": "fail", "commitPerBatch": True}},
            )
            client.post(f"/api/v1/pipelines/{ins_pipe['id']}/validate", json={})
            r_fail = client.post(
                f"/api/v1/pipelines/{ins_pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_fail["status"] == "failed"
            assert r_fail["error"]["code"] == "DESTINATION_CONFLICT"
            assert r_fail["counters"]["rowsFailed"] == 7

            # 4. Transform error mid-run with commitPerBatch=False -> rolls back whole session!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL("TRUNCATE TABLE {tbl}").format(
                        tbl=sql.Identifier(dst_schema, "customers_target")
                    )
                )
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {tbl} (id, full_name, email, balance, note) "
                        "VALUES (8, 'Bad Number', 'bad@example.com', 'not_numeric', NULL)"
                    ).format(tbl=sql.Identifier(src_schema, "customers"))
                )
            client.put(
                f"/api/v1/pipelines/{pipe['id']}",
                json={
                    "syncConfig": {"batchSize": 2, "batchTimeoutSeconds": 20.0},
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": False},
                },
            )
            client.post(f"/api/v1/pipelines/{pipe['id']}/validate", json={})
            r_tf_fail = client.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_tf_fail["status"] == "failed"
            assert r_tf_fail["error"]["code"] == "ROW_TRANSFORM_FAILED"
            assert r_tf_fail["error"]["phase"] == "transform"
            assert r_tf_fail["counters"]["rowsInserted"] == 0
            # Destination remains empty because single-tx rolled back!
            with psycopg.connect(_TEST_DB_URL) as conn:
                cnt = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {tbl}").format(
                        tbl=sql.Identifier(dst_schema, "customers_target")
                    )
                ).fetchone()
                assert cnt is not None and cnt[0] == 0

            # 5. Empty source table (0 rows) -> clean completion
            empty_map = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Empty Map {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.empty_items",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.empty_target",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "label",
                            "destinationFieldPath": "label",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{empty_map['id']}/validate")
            empty_pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Empty Pipe {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.empty_items",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.empty_target",
                    "mappingId": empty_map["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 50, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{empty_pipe['id']}/validate", json={})
            r_empty = client.post(
                f"/api/v1/pipelines/{empty_pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_empty["status"] == "completed"
            assert r_empty["counters"]["rowsExtracted"] == 0
            assert r_empty["counters"]["batchesCompleted"] == 0

            # 6. Verify real partial unique index enforces concurrency in DB
            async def _check_db_concurrency_and_recovery() -> None:
                run_repo = app.state.sync_run_repository
                pending = await run_repo.create_pending_run(
                    pipeline_id=empty_pipe["id"],
                    pipeline_version=empty_pipe["pipelineVersion"],
                    mapping_id=empty_map["id"],
                    mapping_version=empty_map["mappingVersion"],
                    write_strategy="insert_only",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{src_schema}.empty_items",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{dst_schema}.empty_target",
                    execution_snapshot={"sourceConnectorType": "PostgreSQL"},
                )
                with pytest.raises(DatabaseConflictError) as conflict_exc:
                    await run_repo.create_pending_run(
                        pipeline_id=empty_pipe["id"],
                        pipeline_version=empty_pipe["pipelineVersion"],
                        mapping_id=empty_map["id"],
                        mapping_version=empty_map["mappingVersion"],
                        write_strategy="insert_only",
                        source_connection_id=src_conn["id"],
                        source_object_key=f"{src_schema}.empty_items",
                        destination_connection_id=dst_conn["id"],
                        destination_object_key=f"{dst_schema}.empty_target",
                        execution_snapshot={"sourceConnectorType": "PostgreSQL"},
                    )
                assert conflict_exc.value.error_code == "PIPELINE_RUN_ALREADY_ACTIVE"

                recovered = await app.state.sync_execution_service.recover_interrupted_runs()
                assert recovered >= 1
                loaded = await run_repo.get_by_id(str(pending.id))
                assert loaded is not None and loaded.status == "failed"
                assert loaded.error is not None and loaded.error.code == "PROCESS_INTERRUPTED"

            asyncio.run(_check_db_concurrency_and_recovery())
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{src_schema}" CASCADE')
            conn.execute(f'DROP SCHEMA IF EXISTS "{dst_schema}" CASCADE')


@pytest.mark.skipif(
    not _TEST_DB_URL or not _TEST_MONGO_URI,
    reason="Both DATABRIDGE_TEST_DATABASE_URL and DATABRIDGE_TEST_MONGO_URI are required.",
)
def test_live_postgresql_and_mongodb_8_cross_database_execution() -> None:
    _apply_all_migrations(_TEST_DB_URL)
    tag = uuid.uuid4().hex[:8]
    pg_schema = f"exec_pg_mongo_{tag}"
    mongo_db_name = f"databridge_test_{tag}"
    mongo_url = urlsplit(_TEST_MONGO_URI)

    mongo_client = pymongo.MongoClient(_TEST_MONGO_URI)
    try:
        mdb = mongo_client[mongo_db_name]
        # Seed MongoDB collection with real documents for both dest upsert and source extraction
        mdb["customers_dest"].insert_one({"_id": 1, "email": "old@example.com", "tier": "bronze"})
        mdb["orders_src"].insert_many(
            [
                {"order_id": 101, "customer_email": "  ANN@SHOP.COM ", "total_str": "49.95"},
                {"order_id": 102, "customer_email": "BEN@SHOP.COM", "total_str": "120.00"},
            ]
        )

        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{pg_schema}"')
            conn.execute(
                f"""
                CREATE TABLE "{pg_schema}"."src_customers" (
                    customer_id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL,
                    tier TEXT NOT NULL
                )
                """
            )
            conn.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (customer_id, email, tier) VALUES "
                    "(1, '  ALICE@NEW.COM ', 'gold'), (2, '  BOB@NEW.COM', 'silver')"
                ).format(tbl=sql.Identifier(pg_schema, "src_customers"))
            )
            conn.execute(
                f"""
                CREATE TABLE "{pg_schema}"."pg_orders_target" (
                    order_id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL,
                    total NUMERIC NOT NULL,
                    origin TEXT NOT NULL
                )
                """
            )

        app = create_app(settings=_live_settings(_TEST_DB_URL))
        with TestClient(app) as client:
            login_live_test_client(client, app)
            pg_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG {tag}"),
            ).json()
            mongo_host = mongo_url.hostname or "127.0.0.1"
            mongo_port = mongo_url.port or 27017
            mongo_conn = client.post(
                "/api/v1/connections",
                json={
                    "name": f"Mongo {tag}",
                    "connectorType": "MongoDB",
                    "config": {
                        "uri": f"mongodb://{mongo_host}:{mongo_port}/{mongo_db_name}",
                        "database": mongo_db_name,
                    },
                },
            ).json()

            assert (
                client.post(
                    f"/api/v1/connections/{pg_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{mongo_conn['id']}/discover",
                    json={},
                ).status_code
                == 200
            )

            # 1. PostgreSQL -> MongoDB upsert
            m_pg_to_mongo = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"PG->Mongo {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_customers",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "customers_dest",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "customer_id",
                            "destinationFieldPath": "_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "email",
                            "destinationFieldPath": "email",
                            "transformRef": {"presetName": "lowercase_trim", "params": {}},
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "tier",
                            "destinationFieldPath": "tier",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_pg_to_mongo['id']}/validate").status_code == 200
            )
            p_pg_to_mongo = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PG->Mongo Pipe {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_customers",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "customers_dest",
                    "mappingId": m_pg_to_mongo["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["_id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_pg_to_mongo['id']}/validate", json={}).json()[
                    "status"
                ]
                == "ready"
            )
            run1 = client.post(
                f"/api/v1/pipelines/{p_pg_to_mongo['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert run1["status"] == "completed"
            assert run1["counters"]["rowsExtracted"] == 2
            assert run1["counters"]["rowsUpdated"] == 1
            assert run1["counters"]["rowsInserted"] == 1
            docs = list(mdb["customers_dest"].find({}).sort("_id", 1))
            assert docs == [
                {"_id": 1, "email": "alice@new.com", "tier": "gold"},
                {"_id": 2, "email": "bob@new.com", "tier": "silver"},
            ]

            # 2. MongoDB -> PostgreSQL insert_only
            m_mongo_to_pg = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Mongo->PG {tag}",
                    "sourceConnectionId": mongo_conn["id"],
                    "sourceObjectKey": "orders_src",
                    "destinationConnectionId": pg_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.pg_orders_target",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "order_id",
                            "destinationFieldPath": "order_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "customer_email",
                            "destinationFieldPath": "email",
                            "transformRef": {"presetName": "lowercase_trim", "params": {}},
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "total_str",
                            "destinationFieldPath": "total",
                            "transformRef": {"presetName": "to_number", "params": {}},
                            "ordinalPosition": 3,
                        },
                        {
                            "mappingType": "constant",
                            "destinationFieldPath": "origin",
                            "constantValue": "mongo_orders",
                            "ordinalPosition": 4,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_mongo_to_pg['id']}/validate").status_code == 200
            )
            p_mongo_to_pg = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Mongo->PG Pipe {tag}",
                    "sourceConnectionId": mongo_conn["id"],
                    "sourceObjectKey": "orders_src",
                    "destinationConnectionId": pg_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.pg_orders_target",
                    "mappingId": m_mongo_to_pg["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 10, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{p_mongo_to_pg['id']}/validate", json={})
            run2 = client.post(
                f"/api/v1/pipelines/{p_mongo_to_pg['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert run2["status"] == "completed"
            assert run2["counters"]["rowsInserted"] == 2
            with psycopg.connect(_TEST_DB_URL) as conn:
                pg_orders = conn.execute(
                    sql.SQL(
                        "SELECT order_id, email, total, origin FROM {tbl} ORDER BY order_id"
                    ).format(tbl=sql.Identifier(pg_schema, "pg_orders_target"))
                ).fetchall()
            assert len(pg_orders) == 2
            assert pg_orders[0][1] == "ann@shop.com"
            assert float(pg_orders[0][2]) == 49.95
            assert pg_orders[1][3] == "mongo_orders"

            # 3. MongoDB insert_only duplicate conflict fails cleanly
            client.put(
                f"/api/v1/pipelines/{p_pg_to_mongo['id']}",
                json={"writeStrategy": "insert_only", "writeConfig": {"conflictBehavior": "fail"}},
            )
            client.post(f"/api/v1/pipelines/{p_pg_to_mongo['id']}/validate", json={})
            dup_mongo_run = client.post(
                f"/api/v1/pipelines/{p_pg_to_mongo['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert dup_mongo_run["status"] == "failed"
            assert dup_mongo_run["error"]["code"] == "DESTINATION_CONFLICT"
    finally:
        mongo_client.drop_database(mongo_db_name)
        mongo_client.close()
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


def test_offline_incremental_api_cursor_lifecycle_mismatch_stale_and_reset() -> None:
    app, ctx = _wire_offline_execution_app()
    _make_pg_connection(app.state.connection_repository, ctx["dst_conn_id"], "PG DW")

    # Dynamically serve batches based on active ExtractorContext
    dynamic_rows: list[list[dict[str, Any]]] = [
        [
            {
                "id": 1,
                "email": "A@EXAMPLE.COM",
                "updated_at": datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
            },
            {
                "id": 2,
                "email": "B@EXAMPLE.COM",
                "updated_at": datetime(2026, 11, 29, 10, 5, tzinfo=UTC),
            },
        ]
    ]
    fake_ext = _FakeSlowPgExtractor(
        [],
        batch_provider=lambda _ectx: dynamic_rows,
    )
    app.state.sync_execution_service._extractor_registry = ExtractorRegistry(
        {"PostgreSQL": fake_ext}  # type: ignore[dict-item]
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        # Create incremental pipeline using updated_at even though mapping only maps id -> id
        p_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline Incremental Customers",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "incremental",
                "syncConfig": {
                    "batchSize": 100,
                    "batchTimeoutSeconds": 20.0,
                    "cursorFieldPath": "updated_at",
                    "cursorStrategy": "timestamp",
                    "lookbackWindowSeconds": 10,
                },
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"], "conflictBehavior": "fail"},
            },
        )
        assert p_resp.status_code == 201
        pipe = p_resp.json()
        pipe_id = pipe["id"]
        assert client.post(f"/api/v1/pipelines/{pipe_id}/validate", json={}).status_code == 200

        # Run 1 (initial) -> advances cursor to 10:05
        run1 = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"waitForCompletion": True},
        )
        assert run1.status_code == 202
        r1 = run1.json()
        assert r1["status"] == "completed"
        assert r1["syncMode"] == "incremental"
        assert r1["cursorStrategy"] == "timestamp"
        assert r1["cursorFieldPath"] == "updated_at"
        assert r1["cursorBefore"] is None
        assert r1["cursorAfter"] == "2026-11-29T10:05:00+00:00"
        assert r1["cursorAdvanced"] is True
        assert fake_ext.recorded_contexts[0].cursor_operator is None
        assert "updated_at" in fake_ext.recorded_contexts[0].source_fields

        # Cursor GET endpoint + pipeline detail cursorState agree
        c_state = client.get(f"/api/v1/pipelines/{pipe_id}/cursor").json()
        assert c_state["cursorState"]["hasCursorState"] is True
        assert c_state["cursorState"]["lastCommittedCursor"] == "2026-11-29T10:05:00+00:00"
        assert c_state["cursorState"]["cursorConfigMatchesPipeline"] is True
        p_detail = client.get(f"/api/v1/pipelines/{pipe_id}").json()
        assert p_detail["cursorState"]["lastCommittedCursor"] == "2026-11-29T10:05:00+00:00"

        # Run 2 (no new rows) -> uses >= 10:05 - 10s = 10:04:50, cursor unchanged
        dynamic_rows.clear()
        run2 = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"waitForCompletion": True},
        ).json()
        assert run2["status"] == "completed"
        assert run2["cursorBefore"] == "2026-11-29T10:05:00+00:00"
        assert run2["cursorAfter"] == "2026-11-29T10:05:00+00:00"
        assert run2["cursorAdvanced"] is False
        assert fake_ext.recorded_contexts[1].cursor_operator == ">="
        assert fake_ext.recorded_contexts[1].cursor_filter_bound == datetime(
            2026, 11, 29, 10, 4, 50, tzinfo=UTC
        )

        # Run 3 simulated stale cursor conflict -> fails run, cursor untouched at 10:05
        dynamic_rows.append(
            [
                {
                    "id": 3,
                    "email": "C@EXAMPLE.COM",
                    "updated_at": datetime(2026, 11, 29, 10, 8, tzinfo=UTC),
                }
            ]
        )
        ctx["cursor_repo"].fail_commit_once = True
        run3 = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"waitForCompletion": True},
        ).json()
        assert run3["status"] == "failed"
        assert run3["error"]["code"] == "STALE_CURSOR_ADVANCEMENT"
        assert run3["cursorAfter"] == "2026-11-29T10:05:00+00:00"
        assert run3["cursorAdvanced"] is False
        assert (
            client.get(f"/api/v1/pipelines/{pipe_id}/cursor").json()["cursorState"][
                "lastCommittedCursor"
            ]
            == "2026-11-29T10:05:00+00:00"
        )

        # Config edit changing write strategy/conflict behavior changes fingerprint -> blocks runs
        # until reverted or explicitly reset
        upd = client.put(
            f"/api/v1/pipelines/{pipe_id}",
            json={
                "writeStrategy": "insert_only",
                "writeConfig": {"conflictKeyFields": [], "conflictBehavior": "skip"},
            },
        )
        assert upd.status_code == 200
        assert client.post(f"/api/v1/pipelines/{pipe_id}/validate", json={}).status_code == 200
        mismatch_state = client.get(f"/api/v1/pipelines/{pipe_id}/cursor").json()["cursorState"]
        assert mismatch_state["cursorConfigMatchesPipeline"] is False
        assert mismatch_state["lastCommittedCursor"] == "2026-11-29T10:05:00+00:00"

        blocked_run = client.post(f"/api/v1/pipelines/{pipe_id}/runs", json={})
        assert blocked_run.status_code == 409
        assert blocked_run.json()["errorCode"] == "CURSOR_CONFIGURATION_MISMATCH"

        # Version conflict on reset returns 409 PIPELINE_VERSION_CONFLICT
        bad_reset = client.post(
            f"/api/v1/pipelines/{pipe_id}/cursor/reset",
            json={"expectedVersion": 1, "reason": "wrong version"},
        )
        assert bad_reset.status_code == 409
        assert bad_reset.json()["errorCode"] == "PIPELINE_VERSION_CONFLICT"

        # Valid cursor reset clears watermark cleanly and increments resetCount
        current_ver = client.get(f"/api/v1/pipelines/{pipe_id}").json()["pipelineVersion"]
        good_reset = client.post(
            f"/api/v1/pipelines/{pipe_id}/cursor/reset",
            json={"expectedVersion": current_ver, "reason": "Reset after lookback adjustment"},
        )
        assert good_reset.status_code == 200
        gr_body = good_reset.json()["cursorState"]
        assert gr_body["lastCommittedCursor"] is None
        assert gr_body["resetCount"] == 1
        assert gr_body["cursorConfigMatchesPipeline"] is True

        # Run 4 executes cleanly after reset
        run4 = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"waitForCompletion": True},
        ).json()
        assert run4["status"] == "completed"
        assert run4["cursorBefore"] is None
        assert run4["cursorAfter"] == "2026-11-29T10:08:00+00:00"
        assert run4["cursorAdvanced"] is True

        # Archive blocks further reset
        arch_ver = client.get(f"/api/v1/pipelines/{pipe_id}").json()["pipelineVersion"]
        assert (
            client.post(
                f"/api/v1/pipelines/{pipe_id}/archive", json={"expectedVersion": arch_ver}
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/pipelines/{pipe_id}/cursor/reset",
                json={"reason": "blocked on archive"},
            ).status_code
            == 409
        )

        # Unsupported incremental connector (MySQL destination) returns 409
        # INCREMENTAL_EXECUTION_UNSUPPORTED
        mysql_app, mysql_ctx = _wire_offline_execution_app()
        with TestClient(mysql_app, raise_server_exceptions=False) as m_client:
            mp = m_client.post(
                "/api/v1/pipelines",
                json={
                    "name": "MySQL Incremental Blocked",
                    "sourceConnectionId": mysql_ctx["src_conn_id"],
                    "sourceObjectKey": "public.customers",
                    "destinationConnectionId": mysql_ctx["dst_conn_id"],
                    "destinationObjectKey": "dw.customers",
                    "mappingId": mysql_ctx["map_id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 100,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "updated_at",
                        "cursorStrategy": "timestamp",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            assert (
                m_client.post(f"/api/v1/pipelines/{mp['id']}/validate", json={}).status_code == 200
            )
            blocked_mysql = m_client.post(f"/api/v1/pipelines/{mp['id']}/runs", json={})
            assert blocked_mysql.status_code == 422
            assert blocked_mysql.json()["errorCode"] == "CONNECTOR_EXECUTION_UNSUPPORTED"

            # Verify INCREMENTAL_EXECUTION_UNSUPPORTED gate when incremental is disabled
            _make_pg_connection(
                m_client.app.state.connection_repository, mysql_ctx["dst_conn_id"], "PG DW"
            )
            orig_reg = m_client.app.state.sync_execution_service._capability_registry
            pg_no_inc = orig_reg.get("PostgreSQL")
            assert pg_no_inc is not None

            class _NoIncRegistry:
                def get(self, connector_type: str) -> Any:
                    if connector_type == "PostgreSQL":
                        return pg_no_inc.model_copy(
                            update={"incrementalExecutionImplemented": False}
                        )
                    return orig_reg.get(connector_type)

                def list_all(self) -> Any:
                    return orig_reg.list_all()

            m_client.app.state.sync_execution_service._capability_registry = _NoIncRegistry()  # type: ignore[assignment]
            blocked_inc = m_client.post(f"/api/v1/pipelines/{mp['id']}/runs", json={})
            assert blocked_inc.status_code == 422
            assert blocked_inc.json()["errorCode"] == "INCREMENTAL_EXECUTION_UNSUPPORTED"


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_incremental_timestamp_ties_lookback_monotonic_decimal_and_failure() -> (
    None
):
    _apply_all_migrations(_TEST_DB_URL)
    tag = uuid.uuid4().hex[:8]
    src_schema = f"inc_src_{tag}"
    dst_schema = f"inc_dst_{tag}"

    t0 = datetime(2026, 11, 29, 8, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 29, 9, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 29, 9, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 29, 9, 10, 0, tzinfo=UTC)

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{src_schema}"')
            cur.execute(f'CREATE SCHEMA "{dst_schema}"')
            # Timestamp incremental source & destination (shared timestamp tie + bad qty test)
            cur.execute(
                f"""
                CREATE TABLE "{src_schema}"."orders_inc" (
                    id INTEGER PRIMARY KEY,
                    qty_text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE "{dst_schema}"."orders_dst" (
                    id INTEGER PRIMARY KEY,
                    qty INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (id, qty_text, status, updated_at) VALUES "
                    "(1, '5', 'historical', %s), "
                    "(2, '10', 'tie-a', %s), "
                    "(3, '20', 'tie-b', %s)"
                ).format(tbl=sql.Identifier(src_schema, "orders_inc")),
                (t0, t1, t1),
            )

            # High-precision Decimal monotonic ID source & destination
            cur.execute(
                f"""
                CREATE TABLE "{src_schema}"."ledger_events" (
                    seq_no NUMERIC(30, 4) PRIMARY KEY,
                    note TEXT NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE "{dst_schema}"."ledger_target" (
                    seq_no NUMERIC(30, 4) PRIMARY KEY,
                    note TEXT NOT NULL
                )
                """
            )
            cur.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (seq_no, note) VALUES "
                    "(99999999999999999999.0001, 'first'), "
                    "(99999999999999999999.0002, 'second')"
                ).format(tbl=sql.Identifier(src_schema, "ledger_events"))
            )

    app = create_app(settings=_live_settings(_TEST_DB_URL))
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG Inc Src {tag}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG Inc Dst {tag}"),
            ).json()
            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [src_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [dst_schema]}},
                ).status_code
                == 200
            )

            # Mapping for orders_inc -> orders_dst
            orders_map = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Orders Inc Map {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.orders_inc",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.orders_dst",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "transform",
                            "sourceFieldPath": "qty_text",
                            "destinationFieldPath": "qty",
                            "transformRef": {"presetName": "to_integer", "params": {}},
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "status",
                            "destinationFieldPath": "status",
                            "ordinalPosition": 3,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "updated_at",
                            "destinationFieldPath": "updated_at",
                            "ordinalPosition": 4,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{orders_map['id']}/validate").status_code == 200

            p_ts = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PG TS Inc {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.orders_inc",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.orders_dst",
                    "mappingId": orders_map["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 2,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "updated_at",
                        "cursorStrategy": "timestamp",
                        "lookbackWindowSeconds": 2,
                        "initialCursorValue": t1.isoformat(),
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_ts['id']}/validate", json={}).status_code == 200
            )

            # Run 1: extracts >= t1 (rows 2 & 3, skipping row 1 at t0), commits t1
            r1 = client.post(
                f"/api/v1/pipelines/{p_ts['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r1["status"] == "completed"
            assert r1["counters"]["rowsExtracted"] == 2
            assert r1["cursorAfter"] == t1.isoformat()
            assert r1["cursorAdvanced"] is True

            # Insert late same-timestamp tie row id=4 at t1, update id=2 at
            # t1-1s (inside lookback!), and insert new row id=5 at t2
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "UPDATE {tbl} SET status = 'lookback-updated', updated_at = %s WHERE id = 2"
                    ).format(tbl=sql.Identifier(src_schema, "orders_inc")),
                    (t1.replace(second=59, minute=59, hour=8),),
                )
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {tbl} (id, qty_text, status, updated_at) VALUES "
                        "(4, '40', 'late-tie-c', %s), "
                        "(5, '50', 'fresh', %s)"
                    ).format(tbl=sql.Identifier(src_schema, "orders_inc")),
                    (t1, t2),
                )

            # Run 2: >= t1 - 2s captures lookback update on id=2, tie id=3, late tie id=4, new id=5!
            r2 = client.post(
                f"/api/v1/pipelines/{p_ts['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r2["status"] == "completed"
            assert r2["counters"]["rowsExtracted"] == 4
            assert r2["cursorAfter"] == t2.isoformat()
            assert r2["cursorAdvanced"] is True
            with psycopg.connect(_TEST_DB_URL) as conn:
                dst_rows = conn.execute(
                    sql.SQL("SELECT id, qty, status FROM {tbl} ORDER BY id").format(
                        tbl=sql.Identifier(dst_schema, "orders_dst")
                    )
                ).fetchall()
            assert dst_rows == [
                (2, 10, "lookback-updated"),
                (3, 20, "tie-b"),
                (4, 40, "late-tie-c"),
                (5, 50, "fresh"),
            ]

            # Failure preservation: insert row 6 with unparseable qty_text at t3 ->
            # run fails & committed cursor stays unchanged at t2
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {tbl} (id, qty_text, status, updated_at) VALUES "
                        "(6, 'not-an-int', 'broken', %s)"
                    ).format(tbl=sql.Identifier(src_schema, "orders_inc")),
                    (t3,),
                )
            r3 = client.post(
                f"/api/v1/pipelines/{p_ts['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r3["status"] == "failed"
            assert r3["cursorAfter"] == t2.isoformat()
            assert r3["cursorAdvanced"] is False
            cursor_after_fail = client.get(f"/api/v1/pipelines/{p_ts['id']}/cursor").json()
            assert cursor_after_fail["cursorState"]["lastCommittedCursor"] == t2.isoformat()

            # High-precision Decimal monotonic ID pipeline
            ledger_map = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Ledger Decimal Map {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.ledger_events",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.ledger_target",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "seq_no",
                            "destinationFieldPath": "seq_no",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "note",
                            "destinationFieldPath": "note",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{ledger_map['id']}/validate").status_code == 200
            p_dec = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PG Decimal Mono {tag}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{src_schema}.ledger_events",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{dst_schema}.ledger_target",
                    "mappingId": ledger_map["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 10,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "seq_no",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_dec['id']}/validate", json={}).status_code == 200
            )

            dec_r1 = client.post(
                f"/api/v1/pipelines/{p_dec['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert dec_r1["status"] == "completed"
            assert dec_r1["counters"]["rowsExtracted"] == 2
            assert dec_r1["cursorAfter"] == "99999999999999999999.0002"

            # Insert .0003 -> strictly > .0002 extracts ONLY 1 row!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {tbl} (seq_no, note) VALUES "
                        "(99999999999999999999.0003, 'third')"
                    ).format(tbl=sql.Identifier(src_schema, "ledger_events"))
                )
            dec_r2 = client.post(
                f"/api/v1/pipelines/{p_dec['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert dec_r2["status"] == "completed"
            assert dec_r2["counters"]["rowsExtracted"] == 1
            assert dec_r2["counters"]["rowsInserted"] == 1
            assert dec_r2["cursorAfter"] == "99999999999999999999.0003"
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{src_schema}" CASCADE')
            conn.execute(f'DROP SCHEMA IF EXISTS "{dst_schema}" CASCADE')


@pytest.mark.skipif(
    not _TEST_DB_URL or not _TEST_MONGO_URI,
    reason="DATABRIDGE_TEST_DATABASE_URL and DATABRIDGE_TEST_MONGO_URI must both be set.",
)
def test_live_mongodb_and_postgres_incremental_execution_and_cursor_safety() -> None:
    _apply_all_migrations(_TEST_DB_URL)
    tag = uuid.uuid4().hex[:8]
    pg_schema = f"mongo_inc_{tag}"
    mongo_db_name = f"databridge_inc_{tag}"

    t1 = datetime(2026, 11, 29, 14, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 29, 14, 10, 0, tzinfo=UTC)

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{pg_schema}"')
            cur.execute(
                f"""
                CREATE TABLE "{pg_schema}"."pg_users_src" (
                    id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL
                )
                """
            )
            cur.execute(
                sql.SQL(
                    "INSERT INTO {tbl} (id, email) VALUES (1, 'a@shop.com'), (2, 'b@shop.com')"
                ).format(tbl=sql.Identifier(pg_schema, "pg_users_src"))
            )
            cur.execute(
                f"""
                CREATE TABLE "{pg_schema}"."mongo_events_dst" (
                    event_id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )

    mongo_client: pymongo.MongoClient[dict[str, Any]] = pymongo.MongoClient(
        _TEST_MONGO_URI, serverSelectionTimeoutMS=5000
    )
    mdb = mongo_client[mongo_db_name]
    try:
        mdb["events_src"].insert_many(
            [
                {"_id": "m1", "event_id": 101, "kind": "signup", "updated_at": t1},
                {"_id": "m2", "event_id": 102, "kind": "checkout", "updated_at": t1},
            ]
        )
        mdb["users_dst"].insert_one({"_id": 99, "email": "seed@shop.com"})

        app = create_app(settings=_live_settings(_TEST_DB_URL))
        with TestClient(app) as client:
            login_live_test_client(client, app)
            pg_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"PG Inc {tag}"),
            ).json()
            mongo_url = urlsplit(_TEST_MONGO_URI)
            mongo_host = mongo_url.hostname or "127.0.0.1"
            mongo_port = mongo_url.port or 27017
            mongo_conn = client.post(
                "/api/v1/connections",
                json={
                    "name": f"Mongo Inc {tag}",
                    "connectorType": "MongoDB",
                    "config": {
                        "uri": f"mongodb://{mongo_host}:{mongo_port}/{mongo_db_name}",
                        "database": mongo_db_name,
                    },
                },
            ).json()
            assert (
                client.post(
                    f"/api/v1/connections/{pg_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{mongo_conn['id']}/discover",
                    json={},
                ).status_code
                == 200
            )

            # 1. MongoDB -> PostgreSQL timestamp incremental (with shared timestamp tie!)
            m_to_pg = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"MongoInc->PG {tag}",
                    "sourceConnectionId": mongo_conn["id"],
                    "sourceObjectKey": "events_src",
                    "destinationConnectionId": pg_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.mongo_events_dst",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "event_id",
                            "destinationFieldPath": "event_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "kind",
                            "destinationFieldPath": "kind",
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "updated_at",
                            "destinationFieldPath": "updated_at",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{m_to_pg['id']}/validate").status_code == 200
            p_m2p = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"MongoInc->PG Pipe {tag}",
                    "sourceConnectionId": mongo_conn["id"],
                    "sourceObjectKey": "events_src",
                    "destinationConnectionId": pg_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.mongo_events_dst",
                    "mappingId": m_to_pg["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 10,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "updated_at",
                        "cursorStrategy": "timestamp",
                        "lookbackWindowSeconds": 0,
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["event_id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_m2p['id']}/validate", json={}).status_code == 200
            )

            r_m1 = client.post(
                f"/api/v1/pipelines/{p_m2p['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_m1["status"] == "completed"
            assert r_m1["counters"]["rowsExtracted"] == 2
            assert r_m1["cursorAfter"] == t1.isoformat()

            # Insert late doc sharing exact t1 + new doc at t2
            mdb["events_src"].insert_many(
                [
                    {"_id": "m3", "event_id": 103, "kind": "tie-late", "updated_at": t1},
                    {"_id": "m4", "event_id": 104, "kind": "refund", "updated_at": t2},
                ]
            )
            r_m2 = client.post(
                f"/api/v1/pipelines/{p_m2p['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_m2["status"] == "completed"
            assert r_m2["cursorAfter"] == t2.isoformat()
            with psycopg.connect(_TEST_DB_URL) as conn:
                dst_ev = conn.execute(
                    sql.SQL("SELECT event_id, kind FROM {tbl} ORDER BY event_id").format(
                        tbl=sql.Identifier(pg_schema, "mongo_events_dst")
                    )
                ).fetchall()
            assert dst_ev == [
                (101, "signup"),
                (102, "checkout"),
                (103, "tie-late"),
                (104, "refund"),
            ]

            # 2. PostgreSQL -> MongoDB monotonic_id incremental
            pg_to_m = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"PGInc->Mongo {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_users_src",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "users_dst",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "email",
                            "destinationFieldPath": "email",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{pg_to_m['id']}/validate").status_code == 200
            p_p2m = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"PGInc->Mongo Pipe {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_users_src",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "users_dst",
                    "mappingId": pg_to_m["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 10,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "id",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_p2m['id']}/validate", json={}).status_code == 200
            )

            pm1 = client.post(
                f"/api/v1/pipelines/{p_p2m['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert pm1["status"] == "completed"
            assert pm1["counters"]["rowsInserted"] == 2
            assert pm1["cursorAfter"] == "2"

            # Add id=3 -> extracts only 1 row, commits "3"
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL("INSERT INTO {tbl} (id, email) VALUES (3, 'c@shop.com')").format(
                        tbl=sql.Identifier(pg_schema, "pg_users_src")
                    )
                )
            pm2 = client.post(
                f"/api/v1/pipelines/{p_p2m['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert pm2["status"] == "completed"
            assert pm2["counters"]["rowsExtracted"] == 1
            assert pm2["cursorAfter"] == "3"

            # Add conflicting id=99 -> destination conflict fails cleanly & keeps cursor "3"
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL("INSERT INTO {tbl} (id, email) VALUES (99, 'dup@shop.com')").format(
                        tbl=sql.Identifier(pg_schema, "pg_users_src")
                    )
                )
            pm3 = client.post(
                f"/api/v1/pipelines/{p_p2m['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert pm3["status"] == "failed"
            assert pm3["error"]["code"] == "DESTINATION_CONFLICT"
            assert (
                client.get(f"/api/v1/pipelines/{p_p2m['id']}/cursor").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "3"
            )
    finally:
        mongo_client.drop_database(mongo_db_name)
        mongo_client.close()
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


def test_offline_task09_checkpoints_retry_cancellation_ambiguous_intervention_and_lease() -> None:
    """Verify Task 09 checkpoints, retry, cancel-during-backoff, intervention, and leases."""
    attempt_calls = {"count": 0}
    sha_fp = "a" * 64

    def fail_first_extract_batch2(_ctx: ExtractorContext, idx: int) -> None:
        if idx == 1:
            attempt_calls["count"] += 1
            if attempt_calls["count"] == 1:
                raise SyncExecutionError(
                    error_code="TRANSIENT_CONNECTION_ERROR",
                    message="Simulated transient timeout on batch 2",
                    phase="extract",
                )

    def provide_batches(ctx: ExtractorContext) -> list[list[dict[str, Any]]]:
        if ctx.resume_keyset_values:
            return [[{"id": 3, "email": "C@EXAMPLE.COM"}, {"id": 4, "email": "D@EXAMPLE.COM"}]]
        return [
            [{"id": 1, "email": "A@EXAMPLE.COM"}, {"id": 2, "email": "B@EXAMPLE.COM"}],
            [{"id": 3, "email": "C@EXAMPLE.COM"}, {"id": 4, "email": "D@EXAMPLE.COM"}],
        ]

    app, ctx = _wire_offline_execution_app(
        batch_provider=provide_batches,
        batch_fail_fn=fail_first_extract_batch2,
        retry_policy=RetryPolicy(base_delay_seconds=0.05, max_delay_seconds=0.1),
    )
    _make_pg_connection(app.state.connection_repository, ctx["dst_conn_id"], "PG DW")

    with TestClient(app) as client:
        p_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline T09 Retry Pipe",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "incremental",
                "syncConfig": {
                    "batchSize": 2,
                    "batchTimeoutSeconds": 20.0,
                    "maxRetries": 2,
                    "cursorFieldPath": "id",
                    "cursorStrategy": "monotonic_id",
                },
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        )
        assert p_resp.status_code == 201, p_resp.text
        pipe_id = p_resp.json()["id"]
        assert client.post(f"/api/v1/pipelines/{pipe_id}/validate", json={}).status_code == 200

        # 1) Transient batch-2 failure retries automatically and resumes from batch 1 keyset
        r1 = client.post(
            f"/api/v1/pipelines/{pipe_id}/runs",
            json={"waitForCompletion": True},
        )
        assert r1.status_code == 202, r1.text
        d1 = r1.json()
        assert d1["status"] == "completed"
        assert d1["retryAttempt"] == 1
        assert d1["counters"]["batchesCompleted"] == 2
        assert d1["counters"]["rowsInserted"] == 4
        assert d1["cursorAfter"] == "4"
        assert d1["cursorAdvanced"] is True

        cps = client.get(f"/api/v1/runs/{d1['id']}/checkpoints").json()
        assert cps["total"] == 2
        assert [c["sequenceNo"] for c in cps["items"]] == [1, 2]
        assert all(c["checkpointState"] == "committed" for c in cps["items"])
        assert cps["items"][0]["sourceBoundary"]["lastKeyValues"] == [2]

        rel = client.get(f"/api/v1/runs/{d1['id']}/reliability").json()
        assert rel["idempotencyMode"] == "pg_upsert_conflict_key"
        assert rel["replaySafe"] is True
        assert rel["checkpointCounts"]["committed"] == 2

    # 2) Duplicate checkpoint idempotency key / sequence rejected cleanly
    cp_repo: _InMemoryCheckpointRepo = ctx["checkpoint_repo"]
    with pytest.raises(DatabaseConflictError) as exc_dup:
        asyncio.run(
            cp_repo.insert_checkpoint(
                run_id=d1["id"],
                pipeline_id=pipe_id,
                sequence_no=1,
                idempotency_key="dup-key",
                source_boundary={"rowCount": 2},
                snapshot_fingerprint=sha_fp,
                rows_extracted=2,
                rows_transformed=2,
                idempotency_strategy="pg_upsert_conflict_key",
            )
        )
    assert exc_dup.value.error_code == "DUPLICATE_CHECKPOINT"

    # 3) Cancel while sleeping in retry backoff terminates cleanly without advancing cursor
    def always_fail_transient(_ctx: ExtractorContext, _idx: int) -> None:
        raise SyncExecutionError(
            error_code="TRANSIENT_CONNECTION_ERROR",
            message="Transient outage",
            phase="extract",
        )

    app_cancel, ctx_cancel = _wire_offline_execution_app(
        extractor_batches=[[{"id": 10, "email": "X@EXAMPLE.COM"}]],
        batch_fail_fn=always_fail_transient,
        retry_policy=RetryPolicy(base_delay_seconds=2.5, max_delay_seconds=3.0),
    )
    _make_pg_connection(app_cancel.state.connection_repository, ctx_cancel["dst_conn_id"], "PG DW")
    with TestClient(app_cancel) as client:
        p_c = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline T09 Cancel Backoff Pipe",
                "sourceConnectionId": ctx_cancel["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx_cancel["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx_cancel["map_id"],
                "syncMode": "incremental",
                "syncConfig": {
                    "batchSize": 2,
                    "batchTimeoutSeconds": 20.0,
                    "maxRetries": 3,
                    "cursorFieldPath": "id",
                    "cursorStrategy": "monotonic_id",
                },
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        ).json()
        assert client.post(f"/api/v1/pipelines/{p_c['id']}/validate", json={}).status_code == 200

        started = client.post(
            f"/api/v1/pipelines/{p_c['id']}/runs",
            json={"waitForCompletion": False},
        ).json()
        run_id_c = started["id"]
        deadline = time.monotonic() + 3.0
        cur_run: dict[str, Any] = {}
        while time.monotonic() < deadline:
            cur_run = client.get(f"/api/v1/runs/{run_id_c}").json()
            if cur_run["status"] == "retrying":
                break
            time.sleep(0.02)
        assert cur_run["status"] == "retrying"
        assert client.post(f"/api/v1/runs/{run_id_c}/cancel").status_code == 202

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            cur_run = client.get(f"/api/v1/runs/{run_id_c}").json()
            if cur_run["status"] == "cancelled":
                break
            time.sleep(0.02)
        assert cur_run["status"] == "cancelled"
        assert cur_run["cursorAdvanced"] is False

    # 4) Ambiguous write timeout on non-idempotent insert_only(fail) -> intervention_required
    def write_ambiguous(_ctx: WriterContext, _rows: list[dict[str, Any]], _call: int) -> None:
        raise TimeoutError("Socket drop mid-write")

    app_amb, ctx_amb = _wire_offline_execution_app(
        extractor_batches=[[{"id": 21, "email": "AMB@EXAMPLE.COM"}]],
        write_fail_fn=write_ambiguous,
    )
    _make_pg_connection(app_amb.state.connection_repository, ctx_amb["dst_conn_id"], "PG DW")
    with TestClient(app_amb) as client:
        p_a = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline T09 Ambiguous Pipe",
                "sourceConnectionId": ctx_amb["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx_amb["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx_amb["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 2, "batchTimeoutSeconds": 20.0},
                "writeStrategy": "insert_only",
                "writeConfig": {"conflictBehavior": "fail"},
            },
        ).json()
        assert client.post(f"/api/v1/pipelines/{p_a['id']}/validate", json={}).status_code == 200
        r_amb = client.post(
            f"/api/v1/pipelines/{p_a['id']}/runs",
            json={"waitForCompletion": True},
        )
        assert r_amb.status_code == 202
        d_amb = r_amb.json()
        assert d_amb["status"] == "intervention_required"
        assert d_amb["error"]["code"] == "AMBIGUOUS_WRITE_OUTCOME"

        # Unsafe resume MUST be refused with 409 UNSAFE_RECOVERY_REPLAY
        refused = client.post(
            f"/api/v1/runs/{d_amb['id']}/recover",
            json={"action": "resume"},
        )
        assert refused.status_code == 409
        assert refused.json()["errorCode"] == "UNSAFE_RECOVERY_REPLAY"

        # Abort transitions cleanly to cancelled & unlocks pipeline
        aborted = client.post(
            f"/api/v1/runs/{d_amb['id']}/recover",
            json={"action": "abort"},
        )
        assert aborted.status_code == 202
        assert aborted.json()["status"] == "cancelled"
        assert aborted.json()["error"]["code"] == "INTERVENTION_ABORTED"

    # 5) Stale lease claim rejected and concurrent claim blocked
    run_repo_amb: _InMemorySyncRunRepo = ctx_amb["run_repo"]
    claimed_once = asyncio.run(
        run_repo_amb.claim_run_for_recovery(
            d_amb["id"],
            claim_id="worker-a",
            allow_from_statuses=("cancelled",),
        )
    )
    assert claimed_once is not None
    assert (
        asyncio.run(
            run_repo_amb.claim_run_for_recovery(
                d_amb["id"],
                claim_id="worker-b",
                allow_from_statuses=("recovering",),
            )
        )
        is None
    )
    with pytest.raises(DatabaseConflictError) as exc_stale:
        asyncio.run(
            run_repo_amb.update_progress(
                d_amb["id"],
                SyncRunCounters(),
                expected_claim_id="worker-b",
            )
        )
    assert exc_stale.value.error_code == "STALE_RECOVERY_CLAIM"


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task09_checkpoints_restart_recovery_retry_and_ambiguity() -> None:
    """Verify Task 09 checkpoints, restart keyset recovery, safe/unsafe ambiguity in real PG 16."""
    _apply_all_migrations(_TEST_DB_URL)

    pg_schema = f"t09_pg_{uuid.uuid4().hex[:8]}"
    sha_fp = "b" * 64

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_orders (
                    id INT PRIMARY KEY,
                    customer_email TEXT NOT NULL,
                    total_cents INT NOT NULL
                );
                CREATE TABLE {sch}.dst_orders_inc (
                    id INT PRIMARY KEY,
                    customer_email TEXT NOT NULL,
                    total_cents INT NOT NULL
                );
                CREATE TABLE {sch}.dst_orders_upsert (
                    id INT PRIMARY KEY,
                    customer_email TEXT NOT NULL,
                    total_cents INT NOT NULL
                );
                INSERT INTO {sch}.src_orders (id, customer_email, total_cents) VALUES
                    (1, 'alice@example.com', 100),
                    (2, 'bob@example.com', 200),
                    (3, 'carol@example.com', 300),
                    (4, 'dave@example.com', 400);
                """
            ).format(sch=sch)
        )

    settings = _live_settings(_TEST_DB_URL)
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T09 PG Src {pg_schema}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T09 PG Dst {pg_schema}"),
            ).json()

            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )

            # Mappings for dst_orders_inc and dst_orders_upsert
            m_inc = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"M Inc {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders_inc",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "customer_email",
                            "destinationFieldPath": "customer_email",
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "total_cents",
                            "destinationFieldPath": "total_cents",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_inc['id']}/validate", json={}).status_code == 200
            )

            m_ups = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"M Upsert {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders_upsert",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "customer_email",
                            "destinationFieldPath": "customer_email",
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "total_cents",
                            "destinationFieldPath": "total_cents",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_ups['id']}/validate", json={}).status_code == 200
            )

            p_inc = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T09 PG Inc {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders_inc",
                    "mappingId": m_inc["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 2,
                        "batchTimeoutSeconds": 20.0,
                        "maxRetries": 2,
                        "cursorFieldPath": "id",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{p_inc['id']}/validate", json={})

            p_ups = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T09 PG Upsert {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders_upsert",
                    "mappingId": m_ups["id"],
                    "syncMode": "full",
                    "syncConfig": {
                        "batchSize": 2,
                        "batchTimeoutSeconds": 20.0,
                        "maxRetries": 2,
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{p_ups['id']}/validate", json={})

            # 1) Normal multi-batch incremental run produces 2 committed checkpoints + cursor='4'
            r_ok = client.post(
                f"/api/v1/pipelines/{p_inc['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_ok["status"] == "completed"
            assert r_ok["counters"]["batchesCompleted"] == 2
            assert r_ok["counters"]["rowsInserted"] == 4
            assert r_ok["cursorAfter"] == "4"
            cps_ok = client.get(f"/api/v1/runs/{r_ok['id']}/checkpoints").json()
            assert cps_ok["total"] == 2
            assert [c["checkpointState"] for c in cps_ok["items"]] == ["committed", "committed"]

            # Direct DB UNIQUE constraint test (DUPLICATE_CHECKPOINT) via CheckpointRepository
            with pytest.raises(DatabaseConflictError) as dup_exc:
                asyncio.run(
                    app.state.checkpoint_repository.insert_checkpoint(
                        run_id=r_ok["id"],
                        pipeline_id=p_inc["id"],
                        sequence_no=1,
                        idempotency_key="forced-dup",
                        source_boundary={"rowCount": 2},
                        snapshot_fingerprint=sha_fp,
                        rows_extracted=2,
                        rows_transformed=2,
                        idempotency_strategy="pg_insert_fail_non_idempotent",
                    )
                )
            assert dup_exc.value.error_code == "DUPLICATE_CHECKPOINT"

            # 2) Simulate mid-run crash AFTER Batch 1 committed (id 5..6 written, 7..8 pending)
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                sch = sql.Identifier(pg_schema)
                conn.execute(
                    sql.SQL(
                        """
                        INSERT INTO {sch}.src_orders (id, customer_email, total_cents) VALUES
                            (5, 'eve@example.com', 500),
                            (6, 'frank@example.com', 600),
                            (7, 'grace@example.com', 700),
                            (8, 'heidi@example.com', 800);
                        INSERT INTO {sch}.dst_orders_inc (id, customer_email, total_cents) VALUES
                            (5, 'eve@example.com', 500),
                            (6, 'frank@example.com', 600);
                        """
                    ).format(sch=sch)
                )

            async def _seed_inc_crash() -> SyncRunResponse:
                run = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_inc["id"],
                    pipeline_version=r_ok["pipelineVersion"],
                    mapping_id=m_inc["id"],
                    mapping_version=r_ok["mappingVersion"],
                    sync_mode="incremental",
                    write_strategy="insert_only",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_orders",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_orders_inc",
                    execution_snapshot=r_ok["executionSnapshot"],
                    cursor_strategy="monotonic_id",
                    cursor_field_path="id",
                    cursor_before="4",
                    max_retries=2,
                    idempotency_mode="pg_insert_fail_non_idempotent",
                )
                await app.state.sync_run_repository.mark_running(str(run.id))
                cp1 = await app.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run.id),
                    pipeline_id=p_inc["id"],
                    sequence_no=1,
                    idempotency_key=f"{run.id}:1:sim",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 2,
                        "syncMode": "incremental",
                        "connectorType": "PostgreSQL",
                        "cursorFieldPath": "id",
                        "cursorCanonicalType": "integer",
                        "minCursorValue": "5",
                        "maxCursorValue": "6",
                        "keyFields": ["id"],
                        "lastKeyValues": [6],
                    },
                    snapshot_fingerprint=sha_fp,
                    rows_extracted=2,
                    rows_transformed=2,
                    idempotency_strategy="pg_insert_fail_non_idempotent",
                )
                await app.state.checkpoint_repository.mark_committed(
                    str(cp1.id), rows_inserted=2, rows_updated=0, rows_skipped=0
                )
                return run

            crashed_run = asyncio.run(_seed_inc_crash())
            # Cursor must STILL be "4" prior to recovery completion
            assert (
                client.get(f"/api/v1/pipelines/{p_inc['id']}/cursor").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "4"
            )

        # Restart recovery with fresh app resumes from seq 1 keyset (id > 6) -> no conflict
        app2 = create_app(settings)
        with TestClient(app2) as client2:
            asyncio.run(
                app2.state.sync_execution_service.recover_interrupted_runs(wait_for_resumed=True)
            )
            login_live_test_client(client2, app2)
            rec_run = client2.get(f"/api/v1/runs/{crashed_run.id}").json()
            assert rec_run["status"] == "completed"
            assert rec_run["recoveryCount"] == 1
            assert rec_run["resumedFromCheckpointSeq"] == 1
            assert rec_run["counters"]["batchesCompleted"] == 2
            assert rec_run["counters"]["rowsInserted"] == 4
            assert rec_run["cursorAfter"] == "8"
            assert (
                client2.get(f"/api/v1/pipelines/{p_inc['id']}/cursor").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "8"
            )
            # Verify destination has exactly 8 rows (no duplicate attempts on 5,6)
            with psycopg.connect(_TEST_DB_URL) as conn:
                dst_cnt = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_orders_inc").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone()[0]
                assert dst_cnt == 8

            # 3) Ambiguous mid-batch write crash on upsert -> intervention_required -> safe replay!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                sch = sql.Identifier(pg_schema)
                conn.execute(sql.SQL("DELETE FROM {sch}.src_orders WHERE id > 4").format(sch=sch))
                conn.execute(
                    sql.SQL(
                        """
                        INSERT INTO {sch}.dst_orders_upsert (id, customer_email, total_cents)
                        VALUES (1, 'alice@example.com', 100),
                               (2, 'bob@example.com', 200),
                               (3, 'carol@example.com', 300),
                               (4, 'dave@example.com', 400);
                        """
                    ).format(sch=sch)
                )
            r_ups_base = client2.post(
                f"/api/v1/pipelines/{p_ups['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_ups_base["status"] == "completed"

            async def _seed_ups_amb() -> SyncRunResponse:
                run = await app2.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_ups["id"],
                    pipeline_version=r_ups_base["pipelineVersion"],
                    mapping_id=m_ups["id"],
                    mapping_version=r_ups_base["mappingVersion"],
                    sync_mode="full",
                    write_strategy="upsert",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_orders",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_orders_upsert",
                    execution_snapshot=r_ups_base["executionSnapshot"],
                    max_retries=1,
                    idempotency_mode="pg_upsert_conflict_key",
                )
                await app2.state.sync_run_repository.mark_running(str(run.id))
                u_cp1 = await app2.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run.id),
                    pipeline_id=p_ups["id"],
                    sequence_no=1,
                    idempotency_key=f"{run.id}:1:ups",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 2,
                        "syncMode": "full",
                        "connectorType": "PostgreSQL",
                        "keyFields": ["id"],
                        "lastKeyValues": [2],
                    },
                    snapshot_fingerprint=sha_fp,
                    rows_extracted=2,
                    rows_transformed=2,
                    idempotency_strategy="pg_upsert_conflict_key",
                )
                await app2.state.checkpoint_repository.mark_committed(
                    str(u_cp1.id), rows_inserted=0, rows_updated=2, rows_skipped=0
                )
                await app2.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run.id),
                    pipeline_id=p_ups["id"],
                    sequence_no=2,
                    idempotency_key=f"{run.id}:2:ups",
                    checkpoint_state="processing",
                    write_outcome="in_flight",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 2,
                        "syncMode": "full",
                        "connectorType": "PostgreSQL",
                        "keyFields": ["id"],
                        "lastKeyValues": [4],
                    },
                    snapshot_fingerprint=sha_fp,
                    rows_extracted=2,
                    rows_transformed=2,
                    idempotency_strategy="pg_upsert_conflict_key",
                )
                return run

            amb_ups = asyncio.run(_seed_ups_amb())

        app3 = create_app(settings)
        with TestClient(app3) as client3:
            asyncio.run(
                app3.state.sync_execution_service.recover_interrupted_runs(wait_for_resumed=True)
            )
            login_live_test_client(client3, app3)
            paused = client3.get(f"/api/v1/runs/{amb_ups.id}").json()
            assert paused["status"] == "intervention_required"
            rel_paused = client3.get(f"/api/v1/runs/{amb_ups.id}/reliability").json()
            assert rel_paused["replaySafe"] is True
            assert rel_paused["canResume"] is True
            assert rel_paused["checkpointCounts"]["ambiguous"] == 1

            replayed = client3.post(
                f"/api/v1/runs/{amb_ups.id}/recover",
                json={"action": "resume", "waitForCompletion": True},
            )
            assert replayed.status_code == 202, replayed.text
            d_rep = replayed.json()
            assert d_rep["status"] == "completed"
            assert d_rep["resumedFromCheckpointSeq"] == 1
            assert d_rep["counters"]["batchesCompleted"] == 2
            # Upserting existing id 3,4 updates 2 rows + batch 1 had 2 updated = 4 total
            assert d_rep["counters"]["rowsUpdated"] == 4
            ups_cps = client3.get(f"/api/v1/runs/{amb_ups.id}/checkpoints").json()["items"]
            assert [c["checkpointState"] for c in ups_cps] == ["committed", "committed"]
            assert ups_cps[1]["retryCount"] >= 1
            with psycopg.connect(_TEST_DB_URL) as conn:
                cnt_ups = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_orders_upsert").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone()[0]
                assert cnt_ups == 4
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(
    not _TEST_DB_URL or not _TEST_MONGO_URI,
    reason="DATABRIDGE_TEST_DATABASE_URL or DATABRIDGE_TEST_MONGO_URI is not set.",
)
def test_live_mongodb_task09_checkpoints_recovery_and_ambiguity() -> None:
    """Verify Task 09 checkpoints and safe/unsafe ambiguous recovery targeting real MongoDB."""
    _apply_all_migrations(_TEST_DB_URL)

    tag = uuid.uuid4().hex[:8]
    pg_schema = f"t09_m_pg_{tag}"
    mongo_db_name = f"databridge_t09_{tag}"
    mongo_parsed = urlsplit(_TEST_MONGO_URI)
    mongo_host = mongo_parsed.hostname or "127.0.0.1"
    mongo_port = mongo_parsed.port or 27017
    sha_fp = "c" * 64

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.pg_items (
                    id INT PRIMARY KEY,
                    sku TEXT NOT NULL
                );
                INSERT INTO {sch}.pg_items (id, sku) VALUES
                    (1, 'SKU-1'), (2, 'SKU-2'), (3, 'SKU-3');
                """
            ).format(sch=sch)
        )

    mongo_client: pymongo.MongoClient[dict[str, Any]] = pymongo.MongoClient(_TEST_MONGO_URI)
    try:
        mongo_db = mongo_client[mongo_db_name]
        mongo_db["items_upsert"].insert_one({"_id": 999, "sku": "seed"})
        mongo_db["items_insert"].insert_one({"_id": 999, "sku": "seed"})

        settings = _live_settings(_TEST_DB_URL)
        app = create_app(settings)
        with TestClient(app) as client:
            login_live_test_client(client, app)
            pg_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T09 MongoPG Src {tag}"),
            ).json()
            mongo_conn = client.post(
                "/api/v1/connections",
                json={
                    "name": f"T09 Mongo Dst {tag}",
                    "connectorType": "MongoDB",
                    "config": {
                        "uri": f"mongodb://{mongo_host}:{mongo_port}/{mongo_db_name}",
                        "database": mongo_db_name,
                    },
                },
            ).json()

            assert (
                client.post(
                    f"/api/v1/connections/{pg_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(f"/api/v1/connections/{mongo_conn['id']}/discover").status_code == 200
            )
            mongo_db["items_upsert"].delete_many({})
            mongo_db["items_insert"].delete_many({})

            m_ups = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"PG->Mongo Upsert {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_items",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "items_upsert",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "sku",
                            "destinationFieldPath": "sku",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_ups['id']}/validate", json={}).status_code == 200
            )

            m_ins = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"PG->Mongo Insert {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_items",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "items_insert",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "sku",
                            "destinationFieldPath": "sku",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert (
                client.post(f"/api/v1/mappings/{m_ins['id']}/validate", json={}).status_code == 200
            )

            p_ups = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T09 PG->Mongo Upsert {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_items",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "items_upsert",
                    "mappingId": m_ups["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 2,
                        "batchTimeoutSeconds": 20.0,
                        "cursorFieldPath": "id",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["_id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_ups['id']}/validate", json={}).json()["status"]
                == "ready"
            )

            p_ins = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T09 PG->Mongo Insert {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_items",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "items_insert",
                    "mappingId": m_ins["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 2, "batchTimeoutSeconds": 20.0},
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_ins['id']}/validate", json={}).json()["status"]
                == "ready"
            )

            # Seed base upsert run -> id=1..3 in Mongo, checkpoints committed, cursor="3"
            r_base = client.post(
                f"/api/v1/pipelines/{p_ups['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_base["status"] == "completed"
            assert mongo_db["items_upsert"].count_documents({}) == 3

            r_ins_base = client.post(
                f"/api/v1/pipelines/{p_ins['id']}/runs",
                json={"waitForCompletion": True},
            ).json()

            async def _seed_mongo_amb() -> tuple[SyncRunResponse, SyncRunResponse]:
                run_ups = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_ups["id"],
                    pipeline_version=r_base["pipelineVersion"],
                    mapping_id=m_ups["id"],
                    mapping_version=r_base["mappingVersion"],
                    sync_mode="incremental",
                    write_strategy="upsert",
                    source_connection_id=pg_conn["id"],
                    source_object_key=f"{pg_schema}.pg_items",
                    destination_connection_id=mongo_conn["id"],
                    destination_object_key="items_upsert",
                    execution_snapshot=r_base["executionSnapshot"],
                    cursor_strategy="monotonic_id",
                    cursor_field_path="id",
                    cursor_before="0",
                    idempotency_mode="mongo_upsert_conflict_key",
                )
                await app.state.sync_run_repository.mark_running(str(run_ups.id))
                await app.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run_ups.id),
                    pipeline_id=p_ups["id"],
                    sequence_no=1,
                    idempotency_key=f"{run_ups.id}:1:mongo",
                    checkpoint_state="processing",
                    write_outcome="in_flight",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 2,
                        "syncMode": "incremental",
                        "connectorType": "PostgreSQL",
                        "cursorFieldPath": "id",
                        "cursorCanonicalType": "integer",
                        "maxCursorValue": "2",
                        "keyFields": ["id"],
                        "lastKeyValues": [2],
                    },
                    snapshot_fingerprint=sha_fp,
                    rows_extracted=2,
                    rows_transformed=2,
                    idempotency_strategy="mongo_upsert_conflict_key",
                )

                run_ins = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_ins["id"],
                    pipeline_version=r_ins_base["pipelineVersion"],
                    mapping_id=m_ins["id"],
                    mapping_version=r_ins_base["mappingVersion"],
                    sync_mode="full",
                    write_strategy="insert_only",
                    source_connection_id=pg_conn["id"],
                    source_object_key=f"{pg_schema}.pg_items",
                    destination_connection_id=mongo_conn["id"],
                    destination_object_key="items_insert",
                    execution_snapshot=r_ins_base["executionSnapshot"],
                    idempotency_mode="mongo_insert_fail_non_idempotent",
                )
                await app.state.sync_run_repository.mark_running(str(run_ins.id))
                await app.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run_ins.id),
                    pipeline_id=p_ins["id"],
                    sequence_no=1,
                    idempotency_key=f"{run_ins.id}:1:mins",
                    checkpoint_state="processing",
                    write_outcome="in_flight",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 2,
                        "syncMode": "full",
                        "connectorType": "PostgreSQL",
                        "keyFields": ["id"],
                        "lastKeyValues": [2],
                    },
                    snapshot_fingerprint=sha_fp,
                    rows_extracted=2,
                    rows_transformed=2,
                    idempotency_strategy="mongo_insert_fail_non_idempotent",
                )
                return run_ups, run_ins

            r_amb_m, r_amb_ins = asyncio.run(_seed_mongo_amb())

        app2 = create_app(settings)
        with TestClient(app2) as client2:
            asyncio.run(
                app2.state.sync_execution_service.recover_interrupted_runs(wait_for_resumed=True)
            )
            login_live_test_client(client2, app2)
            assert (
                client2.get(f"/api/v1/runs/{r_amb_m.id}").json()["status"]
                == "intervention_required"
            )
            assert (
                client2.get(f"/api/v1/runs/{r_amb_ins.id}").json()["status"]
                == "intervention_required"
            )

            # Unsafe replay on insert_only(fail) rejected with 409 UNSAFE_RECOVERY_REPLAY
            res_bad = client2.post(
                f"/api/v1/runs/{r_amb_ins.id}/recover",
                json={"action": "resume"},
            )
            assert res_bad.status_code == 409
            assert res_bad.json()["errorCode"] == "UNSAFE_RECOVERY_REPLAY"
            assert (
                client2.post(
                    f"/api/v1/runs/{r_amb_ins.id}/recover",
                    json={"action": "abort"},
                ).json()["status"]
                == "cancelled"
            )

            # Safe replay on Mongo upsert succeeds cleanly with zero duplicate docs
            res_ok = client2.post(
                f"/api/v1/runs/{r_amb_m.id}/recover",
                json={"action": "resume", "waitForCompletion": True},
            )
            assert res_ok.status_code == 202, res_ok.text
            d_mongo_rep = res_ok.json()
            assert d_mongo_rep["status"] == "completed"
            assert mongo_db["items_upsert"].count_documents({}) == 3
    finally:
        mongo_client.drop_database(mongo_db_name)
        mongo_client.close()
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


def test_offline_task10_monitoring_logs_metrics_filters_retention_and_security() -> None:
    """Verify Task 10 monitoring logs, metrics, filtering, redaction, and retention."""
    write_attempts = [0]

    def _retry_once_write(_ctx: WriterContext, _rows: list[dict[str, Any]], call_no: int) -> None:
        write_attempts[0] = call_no
        if call_no == 1:
            raise SyncExecutionError(
                error_code="TRANSIENT_DEST_TIMEOUT",
                message="Timeout postgresql://dst_user:DestPassword88!@db:5432/dw during write",
                phase="write",
                retryable=True,
                write_outcome="not_started",
            )

    batches = [
        [{"id": 1, "email": "A@EXAMPLE.COM"}, {"id": 2, "email": "B@EXAMPLE.COM"}],
        [{"id": 3, "email": "C@EXAMPLE.COM"}],
    ]
    app, ctx = _wire_offline_execution_app(
        extractor_batches=batches,
        write_fail_fn=_retry_once_write,
        retry_policy=RetryPolicy(base_delay_seconds=0.01, max_delay_seconds=0.05),
    )
    _make_pg_connection(app.state.connection_repository, ctx["dst_conn_id"], "PG DW")

    with TestClient(app, raise_server_exceptions=False) as client:
        p1 = client.post(
            "/api/v1/pipelines",
            json={
                "name": "MonitorPipe Alpha",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 2, "batchTimeoutSeconds": 30.0, "maxRetries": 2},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"], "conflictBehavior": "fail"},
            },
        ).json()
        assert client.post(f"/api/v1/pipelines/{p1['id']}/validate", json={}).status_code == 200

        # 1. Trigger successful run with 1 transient retry
        r1 = client.post(
            f"/api/v1/pipelines/{p1['id']}/runs",
            json={"waitForCompletion": True},
        )
        assert r1.status_code == 202, r1.text
        run1 = r1.json()
        assert run1["status"] == "completed"
        assert run1["retryAttempt"] == 1
        assert run1["counters"]["rowsInserted"] == 3
        assert run1["attemptedBatches"] >= 3
        assert run1["retriedBatches"] >= 1

        # 2. Structured logs filtering, search, pagination & credential redaction
        logs_all = client.get(f"/api/v1/runs/{run1['id']}/logs?limit=100&offset=0")
        assert logs_all.status_code == 200
        log_payload = logs_all.json()
        assert log_payload["total"] >= 5
        seqs = [item["sequenceNo"] for item in log_payload["items"]]
        assert seqs == sorted(seqs)
        raw_dump = json.dumps(log_payload)
        assert "TopSecretPassword99!" not in raw_dump
        assert "DestPassword88!" not in raw_dump
        assert "dst_user" not in raw_dump

        logs_warn = client.get(f"/api/v1/runs/{run1['id']}/logs?severity=WARNING")
        assert logs_warn.status_code == 200
        assert any(item["eventCode"] == "RETRY_SCHEDULED" for item in logs_warn.json()["items"])

        logs_q = client.get(f"/api/v1/runs/{run1['id']}/logs?q=RETRY_SCHEDULED")
        assert logs_q.status_code == 200
        assert logs_q.json()["total"] >= 1

        assert (
            client.get(
                f"/api/v1/runs/{run1['id']}/logs?startAt=2026-02-01T00:00:00Z&endAt=2026-01-01T00:00:00Z"
            ).status_code
            == 422
        )

        # 3. Run detail + metrics consistency
        detail_res = client.get(f"/api/v1/runs/{run1['id']}/detail")
        metrics_res = client.get(f"/api/v1/runs/{run1['id']}/metrics")
        assert detail_res.status_code == 200
        assert metrics_res.status_code == 200
        detail = detail_res.json()
        metrics = metrics_res.json()
        assert detail["metrics"] == metrics
        assert metrics["processing"]["rowsCommitted"] == 3
        assert metrics["processing"]["retriedBatches"] >= 1
        assert metrics["timing"]["extractDurationMs"] is not None
        assert metrics["timing"]["writeDurationMs"] is not None
        assert len(detail["timeline"]) >= 5

        # 4. Global run search, filtering, sorting, and metrics
        global_list = client.get(
            "/api/v1/runs?q=MonitorPipe&connectorType=PostgreSQL&sortBy=duration_ms"
        )
        assert global_list.status_code == 200
        assert global_list.json()["total"] == 1

        assert client.get("/api/v1/runs?pipelineId=bad-uuid").status_code == 422
        assert (
            client.get(
                "/api/v1/runs?startAt=2026-02-01T00:00:00Z&endAt=2026-01-01T00:00:00Z"
            ).status_code
            == 422
        )

        p_metrics = client.get(f"/api/v1/pipelines/{p1['id']}/metrics?windowHours=24")
        assert p_metrics.status_code == 200
        pm = p_metrics.json()
        assert pm["statusCounts"]["completed"] == 1
        assert pm["successRatePercent"] == 100.0
        assert pm["totalRetryAttempts"] == 1

        g_metrics = client.get("/api/v1/monitoring/metrics?windowHours=24")
        assert g_metrics.status_code == 200
        gm = g_metrics.json()
        assert gm["statusCounts"]["total"] == 1
        assert len(gm["connectorBreakdown"]) == 1

        # 5. Bounded retention: seed 105 aged completed-run logs + active running run log
        log_repo = ctx["log_repo"]
        run_repo = ctx["run_repo"]
        old_ts = datetime.now(UTC) - timedelta(days=45)
        recent_log_count = client.get(f"/api/v1/runs/{run1['id']}/logs").json()["total"]
        asyncio.run(
            log_repo.append_logs(
                [
                    {
                        "id": str(uuid.uuid4()),
                        "run_id": run1["id"],
                        "pipeline_id": p1["id"],
                        "sequence_no": 1000 + idx,
                        "severity": "DEBUG",
                        "event_code": "EXTRACTION_BATCH_READ",
                        "phase": "extract",
                        "message": f"Historical aged log #{idx}",
                        "context": {},
                        "event_at": old_ts,
                    }
                    for idx in range(105)
                ]
            )
        )

        # Add an active run with an old log that MUST stay protected
        active_run = asyncio.run(
            run_repo.create_pending_run(
                pipeline_id=p1["id"],
                pipeline_version=1,
                mapping_id=ctx["map_id"],
                mapping_version=1,
                sync_mode="full",
                write_strategy="upsert",
                source_connection_id=ctx["src_conn_id"],
                source_object_key="public.customers",
                destination_connection_id=ctx["dst_conn_id"],
                destination_object_key="dw.customers",
                execution_snapshot={
                    "sourceConnectorType": "PostgreSQL",
                    "destinationConnectorType": "PostgreSQL",
                },
            )
        )
        run_repo.runs[str(active_run.id)] = active_run.model_copy(update={"status": "running"})
        asyncio.run(
            log_repo.append_logs(
                [
                    {
                        "id": str(uuid.uuid4()),
                        "run_id": str(active_run.id),
                        "pipeline_id": p1["id"],
                        "sequence_no": 1,
                        "severity": "INFO",
                        "event_code": "RUN_STARTED",
                        "phase": "lifecycle",
                        "message": "Active run old heartbeat log",
                        "context": {},
                        "event_at": old_ts,
                    }
                ]
            )
        )

        assert (
            client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": True, "batchLimit": 10},
            ).status_code
            == 422
        )

        dry = client.post(
            "/api/v1/monitoring/logs/retention",
            json={"retentionDays": 30, "dryRun": True, "batchLimit": 100},
        )
        assert dry.status_code == 200
        assert dry.json()["eligibleCount"] == 105
        assert dry.json()["deletedCount"] == 0
        assert dry.json()["activeRunsProtected"] == 1

        prune1 = client.post(
            "/api/v1/monitoring/logs/retention",
            json={"retentionDays": 30, "dryRun": False, "batchLimit": 100},
        )
        assert prune1.status_code == 200
        assert prune1.json()["deletedCount"] == 100
        assert prune1.json()["activeRunsProtected"] == 1

        prune2 = client.post(
            "/api/v1/monitoring/logs/retention",
            json={"retentionDays": 30, "dryRun": False, "batchLimit": 100},
        )
        assert prune2.status_code == 200
        assert prune2.json()["deletedCount"] == 5

        # Active run log remained untouched; recent completed run logs remain intact
        assert client.get(f"/api/v1/runs/{active_run.id}/logs").json()["total"] == 1
        assert client.get(f"/api/v1/runs/{run1['id']}/logs").json()["total"] == recent_log_count


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task10_monitoring_logs_metrics_history_and_retention() -> None:
    """Verify Task 10 observability end-to-end against real PostgreSQL 16 (migration 0009)."""
    _apply_all_migrations(_TEST_DB_URL)

    pg_schema = f"t10_pg_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_items (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    qty INT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE {sch}.dst_items_full (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    qty INT NOT NULL
                );
                CREATE TABLE {sch}.dst_items_inc (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    qty INT NOT NULL
                );
                INSERT INTO {sch}.src_items (id, code, qty, updated_at) VALUES
                    (1, 'sku-a', 10, '2026-01-01T01:00:00+00:00'),
                    (2, 'sku-b', 20, '2026-01-01T02:00:00+00:00'),
                    (3, 'sku-c', 30, '2026-01-01T03:00:00+00:00'),
                    (4, 'sku-d', 40, '2026-01-01T04:00:00+00:00'),
                    (5, 'sku-e', 50, '2026-01-01T05:00:00+00:00');
                """
            ).format(sch=sch)
        )

    settings = _live_settings(_TEST_DB_URL)
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T10 Src {pg_schema}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T10 Dst {pg_schema}"),
            ).json()

            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )

            def _create_pipe(name: str, dst_tbl: str, sync_mode: str) -> dict[str, Any]:
                mp = client.post(
                    "/api/v1/mappings",
                    json={
                        "name": f"Map {name}",
                        "sourceConnectionId": src_conn["id"],
                        "sourceObjectKey": f"{pg_schema}.src_items",
                        "destinationConnectionId": dst_conn["id"],
                        "destinationObjectKey": f"{pg_schema}.{dst_tbl}",
                        "rules": [
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "id",
                                "destinationFieldPath": "id",
                                "ordinalPosition": 1,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "code",
                                "destinationFieldPath": "code",
                                "ordinalPosition": 2,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "qty",
                                "destinationFieldPath": "qty",
                                "ordinalPosition": 3,
                            },
                        ],
                    },
                ).json()
                assert client.post(f"/api/v1/mappings/{mp['id']}/validate").status_code == 200
                sync_cfg: dict[str, Any] = {
                    "batchSize": 2,
                    "batchTimeoutSeconds": 30.0,
                    "maxRetries": 1,
                }
                if sync_mode == "incremental":
                    sync_cfg["cursorFieldPath"] = "id"
                    sync_cfg["cursorStrategy"] = "monotonic_id"
                pipe = client.post(
                    "/api/v1/pipelines",
                    json={
                        "name": name,
                        "sourceConnectionId": src_conn["id"],
                        "sourceObjectKey": f"{pg_schema}.src_items",
                        "destinationConnectionId": dst_conn["id"],
                        "destinationObjectKey": f"{pg_schema}.{dst_tbl}",
                        "mappingId": mp["id"],
                        "syncMode": sync_mode,
                        "syncConfig": sync_cfg,
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"], "conflictBehavior": "fail"},
                    },
                ).json()
                assert (
                    client.post(f"/api/v1/pipelines/{pipe['id']}/validate", json={}).status_code
                    == 200
                )
                return pipe

            pipe_full = _create_pipe(f"T10_Full_{pg_schema}", "dst_items_full", "full")
            pipe_inc = _create_pipe(f"T10_Inc_{pg_schema}", "dst_items_inc", "incremental")

            # 1. Execute full load (3 batches of 2+2+1)
            r_full = client.post(
                f"/api/v1/pipelines/{pipe_full['id']}/runs",
                json={"waitForCompletion": True},
            )
            assert r_full.status_code == 202
            run_full = r_full.json()
            assert run_full["status"] == "completed"
            assert run_full["counters"]["batchesCompleted"] == 3
            assert run_full["attemptedBatches"] == 3
            assert run_full["extractDurationMs"] is not None
            assert run_full["writeDurationMs"] is not None

            # 2. Execute incremental initial load + 2nd delta run
            r_inc1 = client.post(
                f"/api/v1/pipelines/{pipe_inc['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_inc1["status"] == "completed"
            assert r_inc1["cursorAfter"] == "5"

            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {sch}.src_items (id, code, qty, updated_at) "
                        "VALUES (6, 'sku-f', 60, '2026-01-01T06:00:00+00:00')"
                    ).format(sch=sql.Identifier(pg_schema))
                )
            r_inc2 = client.post(
                f"/api/v1/pipelines/{pipe_inc['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_inc2["status"] == "completed"
            assert r_inc2["counters"]["rowsExtracted"] == 1
            assert r_inc2["cursorAfter"] == "6"

            # Check CURSOR_COMMITTED & CHECKPOINT_COMMITTED logs persisted chronologically in PG
            logs_inc2 = client.get(f"/api/v1/runs/{r_inc2['id']}/logs?limit=50").json()
            event_codes = [item["eventCode"] for item in logs_inc2["items"]]
            assert "RUN_STARTED" in event_codes
            assert "CHECKPOINT_COMMITTED" in event_codes
            assert "CURSOR_COMMITTED" in event_codes
            assert "RUN_COMPLETED" in event_codes
            seqs = [item["sequenceNo"] for item in logs_inc2["items"]]
            assert seqs == sorted(seqs)

            # 3. Verify LIKE wildcard escaping & global search / filters / sorting in SQL
            pct_search = client.get("/api/v1/runs?q=%25_not_a_wildcard")
            assert pct_search.status_code == 200
            assert pct_search.json()["total"] == 0

            inc_filtered = client.get(
                f"/api/v1/runs?pipelineId={pipe_inc['id']}&syncMode=incremental"
                "&connectorType=PostgreSQL&sortBy=duration_ms&sortOrder=asc"
            )
            assert inc_filtered.status_code == 200
            inc_items = inc_filtered.json()["items"]
            assert len(inc_items) == 2
            assert (inc_items[0]["durationMs"] or 0) <= (inc_items[1]["durationMs"] or 0)

            # 4. Run detail, run metrics, pipeline metrics, global monitoring percentiles
            det = client.get(f"/api/v1/runs/{run_full['id']}/detail").json()
            met = client.get(f"/api/v1/runs/{run_full['id']}/metrics").json()
            assert det["metrics"] == met
            assert det["metrics"]["processing"]["rowsCommitted"] == 5
            assert len(det["timeline"]) >= 6

            pm = client.get(f"/api/v1/pipelines/{pipe_inc['id']}/metrics?windowHours=24").json()
            assert pm["statusCounts"]["completed"] == 2
            assert pm["totalRowsCommitted"] == 6
            assert pm["p50DurationMs"] is not None
            assert pm["p95DurationMs"] is not None

            gm = client.get(
                f"/api/v1/monitoring/metrics?windowHours=24&pipelineId={pipe_full['id']}"
            ).json()
            assert gm["statusCounts"]["total"] == 1
            assert gm["successRatePercent"] == 100.0

            # 5. Live PostgreSQL retention test protecting active runs
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    "UPDATE sync_execution_logs SET event_at = NOW() - interval '45 days' "
                    "WHERE run_id = %s",
                    (run_full["id"],),
                )

            async def _seed_retention_fixture() -> str:
                active = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=pipe_full["id"],
                    pipeline_version=1,
                    mapping_id=pipe_full["mappingId"],
                    mapping_version=1,
                    sync_mode="full",
                    write_strategy="upsert",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_items",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_items_full",
                    execution_snapshot={
                        "sourceConnectorType": "PostgreSQL",
                        "destinationConnectorType": "PostgreSQL",
                    },
                )
                await app.state.sync_run_repository.mark_running(
                    str(active.id), claim_id=str(uuid.uuid4())
                )
                aged_entries = [
                    {
                        "id": str(uuid.uuid4()),
                        "run_id": run_full["id"],
                        "pipeline_id": pipe_full["id"],
                        "sequence_no": 1000 + idx,
                        "severity": "DEBUG",
                        "event_code": "EXTRACTION_BATCH_READ",
                        "phase": "extract",
                        "message": f"Aged PG log #{idx}",
                        "context": {},
                        "event_at": datetime.now(UTC) - timedelta(days=45),
                    }
                    for idx in range(105)
                ]
                aged_entries.append(
                    {
                        "id": str(uuid.uuid4()),
                        "run_id": str(active.id),
                        "pipeline_id": pipe_full["id"],
                        "sequence_no": 1,
                        "severity": "INFO",
                        "event_code": "RUN_STARTED",
                        "phase": "lifecycle",
                        "message": "Aged active-run log protected from deletion",
                        "context": {},
                        "event_at": datetime.now(UTC) - timedelta(days=45),
                    }
                )
                await app.state.execution_log_repository.append_logs(aged_entries)
                return str(active.id)

            active_id = asyncio.run(_seed_retention_fixture())
            full_log_count = client.get(f"/api/v1/runs/{run_full['id']}/logs?limit=200").json()[
                "total"
            ]
            assert full_log_count >= 110

            dry_pg = client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": True, "batchLimit": 100},
            ).json()
            assert dry_pg["eligibleCount"] >= full_log_count
            assert dry_pg["deletedCount"] == 0
            assert dry_pg["activeRunsProtected"] >= 1

            # Bounded chunk delete (limit=100) deletes exactly 100 rows
            prune_pg1 = client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": False, "batchLimit": 100},
            ).json()
            assert prune_pg1["deletedCount"] == 100
            assert prune_pg1["activeRunsProtected"] >= 1

            # Clean remaining aged completed logs
            client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": False, "batchLimit": 5000},
            )
            assert client.get(f"/api/v1/runs/{run_full['id']}/logs").json()["total"] == 0
            # Active run log stays 100% intact!
            assert client.get(f"/api/v1/runs/{active_id}/logs").json()["total"] == 1
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


def test_offline_task11_scheduling_api_validation_and_dispatch() -> None:
    """Verify all Task 11 REST endpoints, validation, archive auto-disable, and dispatch offline."""
    app, ctx = _wire_offline_execution_app()
    _make_pg_connection(ctx["app_conn_repo"], ctx["dst_conn_id"], "Offline PG Dest")

    with TestClient(app) as client:
        p_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Offline Scheduled Pipe",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 500, "batchTimeoutSeconds": 30.0, "maxRetries": 0},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"], "conflictBehavior": "fail"},
            },
        )
        assert p_resp.status_code == 201
        pipe_id = p_resp.json()["id"]
        assert client.post(f"/api/v1/pipelines/{pipe_id}/validate").json()["status"] == "ready"
        # 1. Preview interval & cron + invalid input rejection
        prev_ok = client.post(
            "/api/v1/schedules/preview",
            json={
                "scheduleType": "cron",
                "cronExpression": "0 */2 * * *",
                "timezone": "Asia/Kolkata",
                "count": 5,
            },
        )
        assert prev_ok.status_code == 200
        assert len(prev_ok.json()["occurrences"]) == 5

        prev_bad_tz = client.post(
            "/api/v1/schedules/preview",
            json={
                "scheduleType": "interval",
                "intervalValue": 10,
                "intervalUnit": "minutes",
                "timezone": "Invalid/Zone",
            },
        )
        assert prev_bad_tz.status_code == 422
        assert prev_bad_tz.json()["errorCode"] == "INVALID_TIMEZONE"

        prev_bad_cron = client.post(
            "/api/v1/schedules/preview",
            json={
                "scheduleType": "cron",
                "cronExpression": "* * *",
                "timezone": "UTC",
            },
        )
        assert prev_bad_cron.status_code == 422
        assert prev_bad_cron.json()["errorCode"] == "INVALID_CRON_EXPRESSION"

        # 2. Unsupported connector (MySQL) rejected cleanly on enabled schedule creation
        mysql_pipe_id = str(uuid.uuid4())
        base_pipe = ctx["pipe_repo"]._rows[pipe_id]
        mysql_src_id = ctx["src_conn_id"]
        # Use a temporary MySQL connection entry
        from app.repositories.connections import ConnectionRecord

        mysql_cid = str(uuid.uuid4())
        now_iso = datetime.now(UTC).isoformat()
        ctx["app_conn_repo"]._records[mysql_cid] = ConnectionRecord(
            id=mysql_cid,
            name="Unsupported MySQL Src",
            connector_type="MySQL",
            description=None,
            endpoint="mysql://127.0.0.1:3306/app",
            config={"host": "127.0.0.1", "port": 3306, "database": "app"},
            auth_configured=True,
            status="Connected",
            last_tested_at=now_iso,
            last_test_status="connected",
            last_error_message=None,
            last_successful_sync=None,
            sync_frequency=None,
            created_at=now_iso,
            updated_at=now_iso,
        )
        ctx["pipe_repo"]._rows[mysql_pipe_id] = base_pipe.model_copy(
            update={
                "id": uuid.UUID(mysql_pipe_id),
                "name": "MySQL Unsupported",
                "sourceConnectionId": uuid.UUID(mysql_cid),
                "sourceConnection": base_pipe.sourceConnection.model_copy(
                    update={"id": uuid.UUID(mysql_cid), "connectorType": "MySQL"}
                )
                if base_pipe.sourceConnection
                else None,
            }
        )
        res_mysql = client.post(
            f"/api/v1/pipelines/{mysql_pipe_id}/schedule",
            json={
                "scheduleType": "interval",
                "intervalValue": 15,
                "intervalUnit": "minutes",
                "timezone": "UTC",
                "isEnabled": True,
                "misfirePolicy": "skip_missed",
            },
        )
        assert res_mysql.status_code == 422
        assert res_mysql.json()["errorCode"] == "CONNECTOR_EXECUTION_UNSUPPORTED"
        del mysql_src_id

        # 3. Create, duplicate 409, read, list, update (with version conflict), disable, enable
        create_res = client.post(
            f"/api/v1/pipelines/{pipe_id}/schedule",
            json={
                "scheduleType": "interval",
                "intervalValue": 5,
                "intervalUnit": "minutes",
                "timezone": "UTC",
                "isEnabled": True,
                "misfirePolicy": "skip_missed",
            },
        )
        assert create_res.status_code == 201
        sched = create_res.json()
        assert sched["scheduleVersion"] == 1
        assert sched["isEnabled"] is True

        dup_res = client.post(
            f"/api/v1/pipelines/{pipe_id}/schedule",
            json={
                "scheduleType": "interval",
                "intervalValue": 5,
                "intervalUnit": "minutes",
                "timezone": "UTC",
                "isEnabled": True,
                "misfirePolicy": "skip_missed",
            },
        )
        assert dup_res.status_code == 409
        assert dup_res.json()["errorCode"] == "SCHEDULE_ALREADY_EXISTS"

        assert client.get(f"/api/v1/pipelines/{pipe_id}/schedule").json()["id"] == sched["id"]
        assert client.get("/api/v1/schedules").json()["total"] == 1

        stale_upd = client.put(
            f"/api/v1/pipelines/{pipe_id}/schedule",
            json={
                "scheduleType": "cron",
                "cronExpression": "*/10 * * * *",
                "timezone": "UTC",
                "isEnabled": True,
                "misfirePolicy": "run_once_if_missed",
                "expectedVersion": 99,
            },
        )
        assert stale_upd.status_code == 409
        assert stale_upd.json()["errorCode"] == "SCHEDULE_VERSION_CONFLICT"

        upd_res = client.put(
            f"/api/v1/pipelines/{pipe_id}/schedule",
            json={
                "scheduleType": "cron",
                "cronExpression": "*/10 * * * *",
                "timezone": "UTC",
                "isEnabled": True,
                "misfirePolicy": "run_once_if_missed",
                "expectedVersion": 1,
            },
        )
        assert upd_res.status_code == 200
        assert upd_res.json()["scheduleVersion"] == 2

        # 4. Trigger scheduler cycle when due & inspect jobs + monitoring filter
        due_at = datetime.fromisoformat(upd_res.json()["nextRunAt"])

        async def _run_and_drain() -> dict[str, int]:
            s = await app.state.scheduler_service.run_once(now_utc=due_at + timedelta(seconds=2))
            tasks = list(app.state.sync_execution_service._active_tasks.values())
            if tasks:
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
            return s

        summary = asyncio.run(_run_and_drain())
        assert summary["materialized"] == 1
        assert summary["dispatched"] == 1

        hist = client.get(f"/api/v1/pipelines/{pipe_id}/schedule/history").json()
        assert hist["total"] == 1
        assert hist["items"][0]["jobStatus"] == "dispatched"
        assert hist["items"][0]["syncRunId"] is not None
        logs = client.get(f"/api/v1/runs/{hist['items'][0]['syncRunId']}/logs").json()["items"]
        assert any(
            log["eventCode"] == "SCHEDULE_TRIGGERED" and log["phase"] == "schedule" for log in logs
        )

        global_jobs = client.get("/api/v1/scheduler/jobs?jobStatus=dispatched").json()
        assert global_jobs["total"] == 1

        runs_sched = client.get("/api/v1/runs?triggerType=scheduled").json()
        assert runs_sched["total"] == 1
        assert runs_sched["items"][0]["triggerType"] == "scheduled"
        assert client.get("/api/v1/runs?triggerType=manual").json()["total"] == 0

        metrics = client.get("/api/v1/monitoring/metrics").json()
        assert metrics["scheduledRuns"] == 1
        assert metrics["manualRuns"] == 0

        status_res = client.get("/api/v1/scheduler/status").json()
        assert status_res["databaseHealthy"] is True
        assert status_res["enabledScheduleCount"] == 1

        # 5. Disable -> enable -> archive auto-disables schedule -> delete retains run history
        dis_res = client.post(f"/api/v1/pipelines/{pipe_id}/schedule/disable", json={})
        assert dis_res.status_code == 200
        assert dis_res.json()["isEnabled"] is False

        en_res = client.post(f"/api/v1/pipelines/{pipe_id}/schedule/enable", json={})
        assert en_res.status_code == 200
        assert en_res.json()["isEnabled"] is True

        arch_res = client.post(
            f"/api/v1/pipelines/{pipe_id}/archive",
            json={"expectedVersion": ctx["pipe_repo"]._rows[pipe_id].pipelineVersion},
        )
        assert arch_res.status_code == 200
        assert client.get(f"/api/v1/pipelines/{pipe_id}/schedule").json()["isEnabled"] is False

        del_res = client.delete(f"/api/v1/pipelines/{pipe_id}/schedule")
        assert del_res.status_code == 200
        assert del_res.json()["deleted"] is True
        assert client.get("/api/v1/runs?triggerType=scheduled").json()["total"] == 1


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task11_scheduling_concurrency_misfire_restart_and_audit() -> None:
    """Verify Task 11 live on PG16: migration, concurrency, misfire, sync, and restart."""
    _apply_all_migrations(_TEST_DB_URL)

    # 1. Verify forward migration 0010 tables and constraints cleanly exist
    with psycopg.connect(_TEST_DB_URL) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                """
                SELECT tablename FROM pg_tables
                WHERE schemaname = 'public'
                  AND tablename IN (
                    'pipeline_schedules', 'scheduled_execution_jobs', 'scheduler_runtime_state'
                  )
                """
            ).fetchall()
        }
        assert tables == {
            "pipeline_schedules",
            "scheduled_execution_jobs",
            "scheduler_runtime_state",
        }
        mig_row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = '0010'"
        ).fetchone()
        assert mig_row is not None

    pg_schema = f"t11_pg_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_orders (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    amount INT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE {sch}.dst_orders (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    amount INT NOT NULL
                );
                INSERT INTO {sch}.src_orders (id, code, amount, updated_at) VALUES
                    (1, 'ord-1', 100, '2026-01-01T01:00:00+00:00'),
                    (2, 'ord-2', 200, '2026-01-01T02:00:00+00:00');
                """
            ).format(sch=sch)
        )

    settings_manual_poll = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_min_interval_seconds=5,
        scheduler_job_lease_seconds=30,
        scheduler_lease_renewal_interval_seconds=10.0,
        scheduler_max_concurrent_executions=10,
    )
    app = create_app(settings_manual_poll)
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T11 Src {pg_schema}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T11 Dst {pg_schema}"),
            ).json()
            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )

            mapping = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"T11 Inc Map {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "code",
                            "destinationFieldPath": "code",
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "amount",
                            "destinationFieldPath": "amount",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{mapping['id']}/validate").status_code == 200

            pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T11 Incremental Pipeline {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_orders",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_orders",
                    "mappingId": mapping["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 100,
                        "cursorFieldPath": "updated_at",
                        "cursorStrategy": "timestamp",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{pipe['id']}/validate").json()["status"] == "ready"
            )

            # Create 10-minute interval schedule
            sched = client.post(
                f"/api/v1/pipelines/{pipe['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 10,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "run_once_if_missed",
                },
            ).json()
            first_due = datetime.fromisoformat(sched["nextRunAt"])

            # 2. Concurrent pollers via asyncio.gather must materialize ONLY 1 job & 1 run!
            svc_a = app.state.scheduler_service
            svc_b = PipelineSchedulerService(
                schedule_repo=app.state.schedule_repository,
                pipeline_repo=app.state.pipeline_repository,
                connection_repo=app.state.connection_repository,
                sync_run_repo=app.state.sync_run_repository,
                execution_service=app.state.sync_execution_service,
                scheduler_enabled=False,
                min_interval_seconds=5,
                max_concurrent_executions=10,
            )

            async def _concurrent_poll_and_wait() -> tuple[dict[str, int], dict[str, int]]:
                r1, r2 = await asyncio.gather(
                    svc_a.run_once(now_utc=first_due + timedelta(seconds=5)),
                    svc_b.run_once(now_utc=first_due + timedelta(seconds=5)),
                )
                tasks = list(app.state.sync_execution_service._active_tasks.values())
                if tasks:
                    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
                return r1, r2

            assert client.portal is not None
            sum_a, sum_b = client.portal.call(_concurrent_poll_and_wait)
            assert sum_a["materialized"] + sum_b["materialized"] == 1
            assert sum_a["dispatched"] + sum_b["dispatched"] == 1

            # Verify 2 rows landed in PG destination and incremental cursor committed
            with psycopg.connect(_TEST_DB_URL) as conn:
                dst_count = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_orders").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone()
                assert dst_count is not None and dst_count[0] == 2

            pipe_after_1 = client.get(f"/api/v1/pipelines/{pipe['id']}").json()
            assert pipe_after_1["cursorState"]["lastCommittedCursor"] is not None

            # Verify SCHEDULE_TRIGGERED telemetry & monitoring filter
            runs_sched = client.get(
                f"/api/v1/runs?pipelineId={pipe['id']}&triggerType=scheduled"
            ).json()
            assert runs_sched["total"] == 1
            run1 = runs_sched["items"][0]
            assert run1["status"] == "completed"
            assert run1["triggerType"] == "scheduled"
            logs1 = client.get(f"/api/v1/runs/{run1['id']}/logs").json()["items"]
            assert any(log["eventCode"] == "SCHEDULE_TRIGGERED" for log in logs1)

            # 3. Insert incremental row & verify overlap skipping when an active run blocks
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        """
                        INSERT INTO {sch}.src_orders (id, code, amount, updated_at)
                        VALUES (3, 'ord-3', 300, '2026-01-01T03:00:00+00:00')
                        """
                    ).format(sch=sql.Identifier(pg_schema))
                )

            sched_v = client.get(f"/api/v1/pipelines/{pipe['id']}/schedule").json()
            second_due = datetime.fromisoformat(sched_v["nextRunAt"])

            async def _simulate_blocking_overlap() -> dict[str, int]:
                blocker = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=pipe["id"],
                    pipeline_version=pipe_after_1["pipelineVersion"],
                    mapping_id=mapping["id"],
                    mapping_version=1,
                    trigger_type="manual",
                    sync_mode="incremental",
                    write_strategy="upsert",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_orders",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_orders",
                    execution_snapshot={
                        "sourceConnectorType": "PostgreSQL",
                        "destinationConnectorType": "PostgreSQL",
                    },
                )
                await app.state.sync_run_repository.mark_running(
                    str(blocker.id), claim_id=str(uuid.uuid4())
                )
                try:
                    return await svc_a.run_once(now_utc=second_due + timedelta(seconds=3))
                finally:
                    await app.state.sync_run_repository.finalize_run(
                        str(blocker.id),
                        status="cancelled",
                        counters=SyncRunCounters(),
                        duration_ms=1,
                    )

            overlap_sum = client.portal.call(_simulate_blocking_overlap)
            assert overlap_sum["skipped"] == 1
            assert overlap_sum["dispatched"] == 0

            # 4. Misfire coalescing + Claimed-before-commit reconciliation + Stale fencing
            sched_now = client.get(f"/api/v1/pipelines/{pipe['id']}/schedule").json()
            third_due = datetime.fromisoformat(sched_now["nextRunAt"])
            # Jump 35 minutes forward (3 missed 10-min intervals -> coalesced to 1 occurrence!)
            jump_utc = third_due + timedelta(minutes=35)

            async def _test_misfire_and_reconciliation() -> None:
                # Materialize without dispatching yet by calling repo directly then claiming
                jobs = await app.state.schedule_repository.poll_and_materialize_due_schedules(
                    now_utc=jump_utc,
                    batch_limit=10,
                    evaluator=lambda s: __import__(
                        "app.services.scheduling.calculator", fromlist=["evaluate_due_schedule"]
                    ).evaluate_due_schedule(
                        schedule_type=s.scheduleType,
                        interval_value=s.intervalValue,
                        interval_unit=s.intervalUnit,
                        cron_expression=s.cronExpression,
                        timezone_name=s.timezone,
                        start_at=s.startAt,
                        due_next_run_at=s.nextRunAt,
                        misfire_policy=s.misfirePolicy,
                        now_utc=jump_utc,
                        max_catchup_occurrences=1,
                    ),
                )
                assert len(jobs) == 1
                claimed = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=jump_utc, limit=5, lease_seconds=30
                )
                assert len(claimed) == 1
                job, old_claim_id = claimed[0]
                # Unexpired lease MUST be protected when another worker runs reconcile_on_startup
                rec_unexp = await svc_a.reconcile_on_startup()
                assert rec_unexp["resetPending"] == 0
                # Simulate lease expiration -> now reclaim_expired_claims resets & fences old claim
                async with app.state.database_manager.connection() as pg_c:
                    await pg_c.execute(
                        "UPDATE scheduled_execution_jobs "
                        "SET claim_expires_at = NOW() - INTERVAL '5 seconds' "
                        "WHERE id = %s",
                        (str(job.id),),
                    )
                rec_res = await svc_a.reconcile_on_startup()
                assert rec_res["resetPending"] >= 1
                with pytest.raises(DatabaseConflictError) as stale_exc:
                    await app.state.schedule_repository.complete_job_terminal(
                        str(job.id),
                        claim_id=old_claim_id,
                        job_status="cancelled",
                        schedule_id=str(job.scheduleId),
                        reason_code="TEST",
                        reason_message="stale",
                    )
                assert stale_exc.value.error_code == "STALE_JOB_CLAIM"

            client.portal.call(_test_misfire_and_reconciliation)

            # Poll cycle picks up the reset pending job & syncs row 3 incrementally
            async def _dispatch_and_wait() -> dict[str, int]:
                s = await svc_a.run_once(now_utc=jump_utc + timedelta(seconds=2))
                tasks = list(app.state.sync_execution_service._active_tasks.values())
                if tasks:
                    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
                return s

            disp_res = client.portal.call(_dispatch_and_wait)
            assert disp_res["dispatched"] == 1
            with psycopg.connect(_TEST_DB_URL) as conn:
                dst_count2 = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_orders").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone()
                assert dst_count2 is not None and dst_count2[0] == 3

            # 5. Live background lifespan restart with 5-second interval & real auto-execution
            client.put(
                f"/api/v1/pipelines/{pipe['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 5,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": False,
                    "misfirePolicy": "skip_missed",
                },
            )
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        """
                        INSERT INTO {sch}.src_orders (id, code, amount, updated_at)
                        VALUES (4, 'ord-4', 400, '2026-01-01T04:00:00+00:00')
                        """
                    ).format(sch=sql.Identifier(pg_schema))
                )
                # Point next_run_at slightly in the past so the live lifespan worker runs it
                conn.execute(
                    """
                    UPDATE pipeline_schedules
                    SET is_enabled = TRUE,
                        next_run_at = NOW() - INTERVAL '1 second',
                        schedule_version = schedule_version + 1
                    WHERE pipeline_id = %s
                    """,
                    (pipe["id"],),
                )

        # Simulated process restart: fresh create_app with scheduler_enabled=True & poll=0.4s
        settings_live_bg = Settings(
            database_url=_TEST_DB_URL,  # type: ignore[arg-type]
            credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
            credential_active_key_id="v1",
            scheduler_enabled=True,
            scheduler_poll_interval_seconds=0.4,
            scheduler_min_interval_seconds=5,
        )
        restarted_app = create_app(settings_live_bg)
        with TestClient(restarted_app) as live_client:
            login_live_test_client(live_client, restarted_app)
            deadline = time.monotonic() + 12.0
            row4_synced = False
            while time.monotonic() < deadline:
                with psycopg.connect(_TEST_DB_URL) as conn:
                    c = conn.execute(
                        sql.SQL("SELECT COUNT(*) FROM {sch}.dst_orders").format(
                            sch=sql.Identifier(pg_schema)
                        )
                    ).fetchone()
                    if c is not None and c[0] == 4:
                        row4_synced = True
                        break
                time.sleep(0.25)
            assert row4_synced is True
            status_live = live_client.get("/api/v1/scheduler/status").json()
            assert status_live["workerRunning"] is True
            assert status_live["databaseHealthy"] is True
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(
    not _TEST_DB_URL or not _TEST_MONGO_URI,
    reason="DATABRIDGE_TEST_DATABASE_URL and DATABRIDGE_TEST_MONGO_URI are required.",
)
def test_live_mongodb_task11_scheduled_full_and_incremental_sync() -> None:
    """Verify Task 11 scheduled execution end-to-end against real MongoDB 8.0 and PostgreSQL 16."""
    _apply_all_migrations(_TEST_DB_URL)

    tag = uuid.uuid4().hex[:8]
    pg_schema = f"t11_mpg_{tag}"
    mongo_db_name = f"databridge_t11_{tag}"
    mongo_parsed = urlsplit(_TEST_MONGO_URI)
    mongo_host = mongo_parsed.hostname or "127.0.0.1"
    mongo_port = mongo_parsed.port or 27017

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.pg_ledger (
                    id INT PRIMARY KEY,
                    entry TEXT NOT NULL,
                    seq INT NOT NULL
                );
                INSERT INTO {sch}.pg_ledger (id, entry, seq) VALUES
                    (1, 'init-1', 10), (2, 'init-2', 20);
                """
            ).format(sch=sch)
        )

    mongo_client: pymongo.MongoClient[dict[str, Any]] = pymongo.MongoClient(_TEST_MONGO_URI)
    try:
        mongo_db = mongo_client[mongo_db_name]
        mongo_db["ledger_copy"].insert_one({"_id": 999, "entry": "seed"})

        settings = Settings(
            database_url=_TEST_DB_URL,  # type: ignore[arg-type]
            credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
            credential_active_key_id="v1",
            scheduler_enabled=False,
            scheduler_min_interval_seconds=5,
        )
        app = create_app(settings)
        with TestClient(app) as client:
            login_live_test_client(client, app)
            pg_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T11 MongoPG {tag}"),
            ).json()
            mongo_conn = client.post(
                "/api/v1/connections",
                json={
                    "name": f"T11 Mongo {tag}",
                    "connectorType": "MongoDB",
                    "config": {
                        "uri": f"mongodb://{mongo_host}:{mongo_port}/{mongo_db_name}",
                        "database": mongo_db_name,
                    },
                },
            ).json()
            assert (
                client.post(
                    f"/api/v1/connections/{pg_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(f"/api/v1/connections/{mongo_conn['id']}/discover").status_code == 200
            )
            mongo_db["ledger_copy"].delete_many({})

            mapping = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"T11 PG->Mongo {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_ledger",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "ledger_copy",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "_id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "entry",
                            "destinationFieldPath": "entry",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{mapping['id']}/validate").status_code == 200
            pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"T11 Mongo Scheduled Sync {tag}",
                    "sourceConnectionId": pg_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.pg_ledger",
                    "destinationConnectionId": mongo_conn["id"],
                    "destinationObjectKey": "ledger_copy",
                    "mappingId": mapping["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 100,
                        "cursorFieldPath": "seq",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["_id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{pipe['id']}/validate").json()["status"] == "ready"
            )

            sched = client.post(
                f"/api/v1/pipelines/{pipe['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            t1 = datetime.fromisoformat(sched["nextRunAt"]) + timedelta(seconds=2)

            async def _run_tick(tick_time: datetime) -> dict[str, int]:
                s = await app.state.scheduler_service.run_once(now_utc=tick_time)
                tasks = list(app.state.sync_execution_service._active_tasks.values())
                if tasks:
                    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
                return s

            assert client.portal is not None
            s1 = client.portal.call(_run_tick, t1)
            assert s1["dispatched"] == 1
            assert mongo_db["ledger_copy"].count_documents({}) == 2
            assert (
                client.get(f"/api/v1/pipelines/{pipe['id']}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "20"
            )

            # Insert new seq=30 row and fire 2nd scheduled tick
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {sch}.pg_ledger (id, entry, seq) VALUES (3, 'inc-3', 30)"
                    ).format(sch=sql.Identifier(pg_schema))
                )
            sched2 = client.get(f"/api/v1/pipelines/{pipe['id']}/schedule").json()
            t2 = datetime.fromisoformat(sched2["nextRunAt"]) + timedelta(seconds=2)
            s2 = client.portal.call(_run_tick, t2)
            assert s2["dispatched"] == 1
            assert mongo_db["ledger_copy"].count_documents({}) == 3
            assert (
                client.get(f"/api/v1/pipelines/{pipe['id']}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "30"
            )
    finally:
        mongo_client.drop_database(mongo_db_name)
        mongo_client.close()
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


def _cleanup_residual_test_runs(db_url: str) -> None:
    """Settle any leftover non-terminal sync_runs/claims from prior tests in shared DB."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = 'cancelled',
                finished_at = COALESCE(finished_at, NOW()),
                updated_at = NOW()
            WHERE status IN ('pending', 'running', 'retrying', 'recovering')
            """
        )
        conn.execute(
            """
            UPDATE pipeline_schedules
            SET is_enabled = FALSE, next_run_at = NULL
            WHERE is_enabled = TRUE
            """
        )
        conn.execute(
            """
            UPDATE scheduled_execution_jobs
            SET job_status = 'cancelled', claim_id = NULL, claim_expires_at = NULL,
                claimed_by_instance_id = NULL
            WHERE job_status IN ('pending', 'claimed')
            """
        )


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task11_global_concurrency_admission_control() -> None:
    """Prove atomic PG admission caps competing schedulers + manual runs at limit=2 across 5."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    pg_schema = f"t11_conc_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        for i in range(1, 6):
            conn.execute(
                sql.SQL(
                    """
                    CREATE TABLE {sch}.src_{i} (id INT PRIMARY KEY, label TEXT NOT NULL);
                    CREATE TABLE {sch}.dst_{i} (id INT PRIMARY KEY, label TEXT NOT NULL);
                    INSERT INTO {sch}.src_{i} (id, label) VALUES (1, 'row-{i}');
                    """
                ).format(sch=sch, i=sql.SQL(str(i)))
            )

    active_tracker = {"current": 0, "max_observed": 0}
    real_pg = PostgresSourceExtractor()

    class _DelayedPgExtractor:
        connector_type = "PostgreSQL"

        async def extract_batches(
            self, ctx: ExtractorContext
        ) -> AsyncIterator[list[dict[str, Any]]]:
            active_tracker["current"] += 1
            active_tracker["max_observed"] = max(
                active_tracker["max_observed"], active_tracker["current"]
            )
            try:
                await asyncio.sleep(0.25)
                async for batch in real_pg.extract_batches(ctx):
                    yield batch
            finally:
                active_tracker["current"] -= 1

    from app.services.execution.extractors import MongoSourceExtractor, MysqlSourceExtractor

    settings = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_min_interval_seconds=5,
        scheduler_max_concurrent_executions=2,
    )
    app = create_app(
        settings,
        extractor_registry=ExtractorRegistry(
            {
                "PostgreSQL": _DelayedPgExtractor(),  # type: ignore[dict-item]
                "MongoDB": MongoSourceExtractor(),
                "MySQL": MysqlSourceExtractor(),
            }
        ),
    )

    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Conc Src {pg_schema}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Conc Dst {pg_schema}"),
            ).json()
            assert (
                client.post(
                    f"/api/v1/connections/{src_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/connections/{dst_conn['id']}/discover",
                    json={"options": {"includeSchemas": [pg_schema]}},
                ).status_code
                == 200
            )

            pipe_ids: list[str] = []
            for i in range(1, 6):
                mp = client.post(
                    "/api/v1/mappings",
                    json={
                        "name": f"Conc Map {i} {pg_schema}",
                        "sourceConnectionId": src_conn["id"],
                        "sourceObjectKey": f"{pg_schema}.src_{i}",
                        "destinationConnectionId": dst_conn["id"],
                        "destinationObjectKey": f"{pg_schema}.dst_{i}",
                        "rules": [
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "id",
                                "destinationFieldPath": "id",
                                "ordinalPosition": 1,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "label",
                                "destinationFieldPath": "label",
                                "ordinalPosition": 2,
                            },
                        ],
                    },
                ).json()
                assert client.post(f"/api/v1/mappings/{mp['id']}/validate").status_code == 200
                p = client.post(
                    "/api/v1/pipelines",
                    json={
                        "name": f"Conc Pipe {i} {pg_schema}",
                        "sourceConnectionId": src_conn["id"],
                        "sourceObjectKey": f"{pg_schema}.src_{i}",
                        "destinationConnectionId": dst_conn["id"],
                        "destinationObjectKey": f"{pg_schema}.dst_{i}",
                        "mappingId": mp["id"],
                        "syncMode": "full",
                        "syncConfig": {"batchSize": 50},
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"]},
                    },
                ).json()
                assert (
                    client.post(f"/api/v1/pipelines/{p['id']}/validate").json()["status"] == "ready"
                )
                pipe_ids.append(p["id"])

            # Schedule pipelines 1..3 (all due within the grace window), keep 4..5 for manual race
            due_candidates: list[datetime] = []
            for pid in pipe_ids[:3]:
                sc = client.post(
                    f"/api/v1/pipelines/{pid}/schedule",
                    json={
                        "scheduleType": "interval",
                        "intervalValue": 1,
                        "intervalUnit": "minutes",
                        "timezone": "UTC",
                        "isEnabled": True,
                        "misfirePolicy": "skip_missed",
                    },
                )
                assert sc.status_code == 201
                due_candidates.append(datetime.fromisoformat(sc.json()["nextRunAt"]))
            due_ref = max(due_candidates) + timedelta(seconds=2)

            svc_a = app.state.scheduler_service
            svc_b = PipelineSchedulerService(
                schedule_repo=app.state.schedule_repository,
                pipeline_repo=app.state.pipeline_repository,
                connection_repo=app.state.connection_repository,
                sync_run_repo=app.state.sync_run_repository,
                execution_service=app.state.sync_execution_service,
                scheduler_enabled=False,
                min_interval_seconds=5,
                max_concurrent_executions=2,
            )

            async def _race_round_one() -> tuple[dict[str, int], dict[str, int], list[int]]:
                # Step A: Two pollers race on 3 due scheduled jobs -> admit at most 2. While those
                # 2 runs are mid-flight (0.25s extractor delay), manual triggers hit 409!
                async def _try_manual(target_pid: str) -> int:
                    try:
                        await app.state.sync_execution_service.trigger_run(target_pid)
                        return 202
                    except DatabaseConflictError as exc:
                        assert exc.error_code == "GLOBAL_CONCURRENCY_LIMIT_REACHED"
                        return 409

                s1, s2 = await asyncio.gather(
                    svc_a.run_once(now_utc=due_ref),
                    svc_b.run_once(now_utc=due_ref),
                )
                assert s1["dispatched"] + s2["dispatched"] == 2

                # Check live DB occupied count while tasks run
                async with app.state.database_manager.connection() as pg_c:
                    row = await (
                        await pg_c.execute(
                            """
                            SELECT
                                (SELECT COUNT(*) FROM sync_runs
                                 WHERE status IN ('pending', 'running', 'retrying', 'recovering'))
                              + (SELECT COUNT(*) FROM scheduled_execution_jobs
                                 WHERE job_status = 'claimed'
                                   AND (claim_expires_at IS NULL OR claim_expires_at >= NOW()))
                            """
                        )
                    ).fetchone()
                    assert row is not None and int(row[0]) <= 2

                m4, m5 = await asyncio.gather(
                    _try_manual(pipe_ids[3]),
                    _try_manual(pipe_ids[4]),
                )
                assert [m4, m5] == [409, 409]

                # Drain running tasks
                while app.state.sync_execution_service._active_tasks:
                    tasks = list(app.state.sync_execution_service._active_tasks.values())
                    await asyncio.gather(*tasks, return_exceptions=True)

                # Step B: Simultaneous contention between 2 pollers (1 due job left on p3)
                # + 2 manual requests (p4, p5) => 3 contenders for 2 global slots!
                r1, r2, bm4, bm5 = await asyncio.gather(
                    svc_a.run_once(now_utc=due_ref + timedelta(milliseconds=100)),
                    svc_b.run_once(now_utc=due_ref + timedelta(milliseconds=100)),
                    _try_manual(pipe_ids[3]),
                    _try_manual(pipe_ids[4]),
                )
                total_admitted = (
                    r1["dispatched"] + r2["dispatched"] + sum(1 for x in (bm4, bm5) if x == 202)
                )
                assert total_admitted <= 2

                while app.state.sync_execution_service._active_tasks:
                    tasks = list(app.state.sync_execution_service._active_tasks.values())
                    await asyncio.gather(*tasks, return_exceptions=True)
                return s1, s2, [m4, m5]

            assert client.portal is not None
            s1, s2, man_res = client.portal.call(_race_round_one)
            assert active_tracker["max_observed"] <= 2
            assert s1["dispatched"] + s2["dispatched"] == 2
            assert man_res == [409, 409]

            # Second wave: claim remaining pending scheduled jobs (from pipelines 1..3) and drain
            async def _drain_remaining() -> None:
                for _ in range(4):
                    await svc_a.run_once(now_utc=due_ref + timedelta(seconds=1))
                    while app.state.sync_execution_service._active_tasks:
                        tasks = list(app.state.sync_execution_service._active_tasks.values())
                        await asyncio.gather(*tasks, return_exceptions=True)

            client.portal.call(_drain_remaining)
            assert active_tracker["max_observed"] <= 2
            with psycopg.connect(_TEST_DB_URL) as conn:
                for i in range(1, 4):
                    c = conn.execute(
                        sql.SQL("SELECT COUNT(*) FROM {sch}.dst_{i}").format(
                            sch=sql.Identifier(pg_schema),
                            i=sql.SQL(str(i)),
                        )
                    ).fetchone()
                    assert c is not None and c[0] == 1
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task11_lease_ownership_and_crash_boundaries() -> None:
    """Verify Worker A vs B lease ownership + all 7 crash boundaries on live PostgreSQL 16."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    pg_schema = f"t11_crash_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_c (
                    id INT PRIMARY KEY,
                    val TEXT NOT NULL,
                    seq INT NOT NULL
                );
                CREATE TABLE {sch}.dst_idem (
                    id INT PRIMARY KEY,
                    val TEXT NOT NULL
                );
                CREATE TABLE {sch}.dst_nonidem (
                    id INT PRIMARY KEY,
                    val TEXT NOT NULL
                );
                INSERT INTO {sch}.src_c (id, val, seq) VALUES
                    (1, 'v1', 10), (2, 'v2', 20);
                """
            ).format(sch=sch)
        )

    settings = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_min_interval_seconds=5,
        scheduler_max_dispatch_attempts=3,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            assert client.portal is not None
            login_live_test_client(client, app)
            src_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Crash Src {pg_schema}"),
            ).json()
            dst_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Crash Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{src_conn['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{dst_conn['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )

            m_idem = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Idem Map {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_c",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_idem",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "val",
                            "destinationFieldPath": "val",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{m_idem['id']}/validate").status_code == 200
            p_idem = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Crash Idem Inc {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_c",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_idem",
                    "mappingId": m_idem["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 1,
                        "cursorFieldPath": "seq",
                        "cursorStrategy": "monotonic_id",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_idem['id']}/validate").json()["status"]
                == "ready"
            )

            m_non = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"NonIdem Map {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_c",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_nonidem",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "val",
                            "destinationFieldPath": "val",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{m_non['id']}/validate").status_code == 200
            p_non = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Crash NonIdem Full {pg_schema}",
                    "sourceConnectionId": src_conn["id"],
                    "sourceObjectKey": f"{pg_schema}.src_c",
                    "destinationConnectionId": dst_conn["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_nonidem",
                    "mappingId": m_non["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "insert_only",
                    "writeConfig": {"conflictBehavior": "fail"},
                },
            ).json()
            assert (
                client.post(f"/api/v1/pipelines/{p_non['id']}/validate").json()["status"] == "ready"
            )

            sc1 = client.post(
                f"/api/v1/pipelines/{p_idem['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            client.post(
                f"/api/v1/pipelines/{p_non['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()

            worker_a = PipelineSchedulerService(
                schedule_repo=app.state.schedule_repository,
                pipeline_repo=app.state.pipeline_repository,
                connection_repo=app.state.connection_repository,
                sync_run_repo=app.state.sync_run_repository,
                execution_service=app.state.sync_execution_service,
                scheduler_enabled=False,
                min_interval_seconds=5,
            )
            worker_b = PipelineSchedulerService(
                schedule_repo=app.state.schedule_repository,
                pipeline_repo=app.state.pipeline_repository,
                connection_repo=app.state.connection_repository,
                sync_run_repo=app.state.sync_run_repository,
                execution_service=app.state.sync_execution_service,
                scheduler_enabled=False,
                min_interval_seconds=5,
            )
            t_due = datetime.fromisoformat(sc1["nextRunAt"]) + timedelta(seconds=2)

            async def _verify_leases_and_boundaries() -> None:
                # 1. Lease ownership: Worker A claims unexpired jobs; Worker B does not steal
                from app.services.scheduling.calculator import evaluate_due_schedule

                await app.state.schedule_repository.poll_and_materialize_due_schedules(
                    now_utc=t_due,
                    batch_limit=10,
                    evaluator=lambda s: evaluate_due_schedule(
                        schedule_type=s.scheduleType,
                        interval_value=s.intervalValue,
                        interval_unit=s.intervalUnit,
                        cron_expression=s.cronExpression,
                        timezone_name=s.timezone,
                        start_at=s.startAt,
                        due_next_run_at=s.nextRunAt,  # type: ignore[arg-type]
                        misfire_policy=s.misfirePolicy,
                        now_utc=t_due,
                    ),
                )
                claimed_a = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=t_due,
                    limit=1,
                    lease_seconds=60,
                    instance_id=worker_a._instance_id,
                )
                claimed_b = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=t_due,
                    limit=1,
                    lease_seconds=60,
                    instance_id=worker_b._instance_id,
                )
                assert len(claimed_a) == 1 and len(claimed_b) == 1
                job_a, cid_a = claimed_a[0]
                job_b, cid_b = claimed_b[0]

                # Worker B reconciles on startup -> MUST NOT steal either valid lease!
                rec_b = await worker_b.reconcile_on_startup()
                assert rec_b == {"reconciledDispatched": 0, "resetPending": 0, "markedFailed": 0}

                # Wrong instance cannot renew Worker A's claim
                assert (
                    await app.state.schedule_repository.renew_job_claim(
                        str(job_a.id),
                        claim_id=cid_a,
                        lease_seconds=60,
                        instance_id=worker_b._instance_id,
                    )
                    is False
                )

                # Clean shutdown of Worker A releases ONLY Worker A's claim; B stays claimed!
                await worker_a.shutdown()
                async with app.state.database_manager.connection() as pg_c:
                    st_a = await (
                        await pg_c.execute(
                            "SELECT job_status FROM scheduled_execution_jobs WHERE id = %s",
                            (str(job_a.id),),
                        )
                    ).fetchone()
                    st_b = await (
                        await pg_c.execute(
                            "SELECT job_status FROM scheduled_execution_jobs WHERE id = %s",
                            (str(job_b.id),),
                        )
                    ).fetchone()
                    assert st_a == ("pending",) and st_b == ("claimed",)

                # Expire Worker B's claim -> stale mutations rejected even before sweep!
                async with app.state.database_manager.connection() as pg_c:
                    await pg_c.execute(
                        "UPDATE scheduled_execution_jobs "
                        "SET claim_expires_at = NOW() - INTERVAL '10 seconds' WHERE id = %s",
                        (str(job_b.id),),
                    )
                assert (
                    await app.state.schedule_repository.renew_job_claim(
                        str(job_b.id),
                        claim_id=cid_b,
                        lease_seconds=60,
                        instance_id=worker_b._instance_id,
                    )
                    is False
                )
                with pytest.raises(DatabaseConflictError) as stale_comp:
                    await app.state.schedule_repository.complete_job_terminal(
                        str(job_b.id),
                        claim_id=cid_b,
                        job_status="cancelled",
                        schedule_id=str(job_b.scheduleId),
                        reason_code="TEST",
                        reason_message="expired",
                    )
                assert stale_comp.value.error_code == "STALE_JOB_CLAIM"

                rec_exp = await worker_b.reconcile_on_startup()
                assert rec_exp["resetPending"] == 1

                # Boundary 4: Error inside atomic_dispatch_run rolls back pending sync_run cleanly
                claim_retry = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=t_due, limit=1, lease_seconds=60
                )
                j_b4, c_b4 = claim_retry[0]
                with pytest.raises(DatabaseConflictError):
                    async with app.state.schedule_repository.transaction() as tx_conn:
                        # atomic_dispatch_run with mismatched expected_schedule_version -> rollback
                        await app.state.schedule_repository.atomic_dispatch_run(
                            job_id=str(j_b4.id),
                            claim_id=c_b4,
                            schedule_id=str(j_b4.scheduleId),
                            scheduled_for=j_b4.scheduledFor,
                            dispatch_delay_ms=0,
                            pipeline_id=str(j_b4.pipelineId),
                            pipeline_version=1,
                            mapping_id=str(
                                m_idem["id"]
                                if str(j_b4.pipelineId) == p_idem["id"]
                                else m_non["id"]
                            ),
                            mapping_version=1,
                            sync_mode="incremental"
                            if str(j_b4.pipelineId) == p_idem["id"]
                            else "full",
                            write_strategy="upsert"
                            if str(j_b4.pipelineId) == p_idem["id"]
                            else "insert_only",
                            source_connection_id=src_conn["id"],
                            source_object_key=f"{pg_schema}.src_c",
                            destination_connection_id=dst_conn["id"],
                            destination_object_key=(
                                f"{pg_schema}.dst_idem"
                                if str(j_b4.pipelineId) == p_idem["id"]
                                else f"{pg_schema}.dst_nonidem"
                            ),
                            execution_snapshot={
                                "sourceConnectorType": "PostgreSQL",
                                "destinationConnectorType": "PostgreSQL",
                            },
                            execution_metadata={},
                            cursor_strategy=None,
                            cursor_field_path=None,
                            cursor_before=None,
                            max_retries=0,
                            idempotency_mode="pg_upsert",
                            expected_schedule_version=999,
                            conn=tx_conn,
                        )

                # Verify ZERO stranded sync_runs created from rolled-back Boundary 4!
                assert await app.state.sync_run_repository.count_active_runs() == 0

                # Reset any claimed test job back to pending for Boundary 5
                async with app.state.database_manager.connection() as pg_c:
                    await pg_c.execute(
                        "UPDATE scheduled_execution_jobs SET job_status = 'pending', "
                        "claim_id = NULL, claim_expires_at = NULL WHERE pipeline_id = %s",
                        (p_idem["id"],),
                    )
                    await pg_c.execute(
                        "UPDATE scheduled_execution_jobs SET job_status = 'pending', "
                        "claim_id = NULL, claim_expires_at = NULL WHERE pipeline_id = %s",
                        (p_non["id"],),
                    )

                # Boundary 5: Committed sync_runs ('pending') + 'dispatched' before launch
                # Re-claim p_idem job -> atomic_dispatch_run commits -> simulate crash pre-launch
                c5 = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=t_due, limit=1, lease_seconds=60
                )
                j5, cid5 = c5[0]
                target_pid5 = str(j5.pipelineId)
                p5_obj = await app.state.pipeline_repository.get_by_id(target_pid5)
                assert p5_obj is not None
                prep5 = await app.state.sync_execution_service.validate_pipeline_for_execution(
                    p5_obj
                )
                run5, disp_j5 = await app.state.schedule_repository.atomic_dispatch_run(
                    job_id=str(j5.id),
                    claim_id=cid5,
                    schedule_id=str(j5.scheduleId),
                    scheduled_for=j5.scheduledFor,
                    dispatch_delay_ms=10,
                    pipeline_id=target_pid5,
                    pipeline_version=p5_obj.pipelineVersion,
                    mapping_id=str(prep5.mapping.id),
                    mapping_version=prep5.mapping.mappingVersion,
                    sync_mode=p5_obj.syncMode,
                    write_strategy=p5_obj.writeStrategy,
                    source_connection_id=str(p5_obj.sourceConnectionId),
                    source_object_key=p5_obj.sourceObjectKey,
                    destination_connection_id=str(p5_obj.destinationConnectionId),
                    destination_object_key=p5_obj.destinationObjectKey,
                    execution_snapshot=prep5.execution_snapshot,
                    execution_metadata=app.state.sync_execution_service.build_execution_metadata(
                        p5_obj, prep5
                    ),
                    cursor_strategy=(prep5.cursor_window.strategy if prep5.cursor_window else None),
                    cursor_field_path=(
                        prep5.cursor_window.field_path if prep5.cursor_window else None
                    ),
                    cursor_before=(
                        prep5.cursor_window.prior_committed_cursor_str
                        if prep5.cursor_window
                        else None
                    ),
                    max_retries=p5_obj.syncConfig.maxRetries,
                    idempotency_mode=prep5.idempotency.strategy,
                )
                assert disp_j5.jobStatus == "dispatched"

                # Restart startup recovery -> marks unstarted pending run PROCESS_INTERRUPTED
                await app.state.sync_execution_service.recover_interrupted_runs()
                await worker_b.reconcile_on_startup()
                run5_after = await app.state.sync_run_repository.get_by_id(str(run5.id))
                assert run5_after is not None and run5_after.status == "failed"
                assert (
                    run5_after.error is not None and run5_after.error.code == "PROCESS_INTERRUPTED"
                )

                # Boundary 6 & 7: Simulated crash after batch #1 committed / ambiguous write
                p_idem_obj = await app.state.pipeline_repository.get_by_id(p_idem["id"])
                assert p_idem_obj is not None
                prep_idem = await app.state.sync_execution_service.validate_pipeline_for_execution(
                    p_idem_obj
                )
                run_b6 = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_idem["id"],
                    pipeline_version=p_idem_obj.pipelineVersion,
                    mapping_id=str(prep_idem.mapping.id),
                    mapping_version=prep_idem.mapping.mappingVersion,
                    trigger_type="scheduled",
                    sync_mode="incremental",
                    write_strategy="upsert",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_c",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_idem",
                    execution_snapshot=prep_idem.execution_snapshot,
                    cursor_strategy="monotonic_id",
                    cursor_field_path="seq",
                    idempotency_mode=prep_idem.idempotency.strategy,
                )
                await app.state.sync_run_repository.mark_running(str(run_b6.id))
                # Write batch #1 row directly & record committed checkpoint #1 (simulating mid-run
                # crash where batch 1 wrote id=1 & committed checkpoint 1, cursor stays NULL)
                async with app.state.database_manager.connection() as pg_c:
                    await pg_c.execute(
                        sql.SQL("INSERT INTO {sch}.dst_idem (id, val) VALUES (1, 'v1')").format(
                            sch=sql.Identifier(pg_schema)
                        )
                    )
                await app.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run_b6.id),
                    pipeline_id=p_idem["id"],
                    sequence_no=1,
                    idempotency_key=f"{run_b6.id}:1:pg",
                    checkpoint_state="committed",
                    write_outcome="committed",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 1,
                        "syncMode": "incremental",
                        "connectorType": "PostgreSQL",
                        "cursorFieldPath": "seq",
                        "cursorCanonicalType": "integer",
                        "maxCursorValue": "10",
                        "keyFields": ["id"],
                        "lastKeyValues": [1],
                    },
                    snapshot_fingerprint="a" * 64,
                    rows_extracted=1,
                    rows_transformed=1,
                    idempotency_strategy=prep_idem.idempotency.strategy,
                )
                # Cursor BEFORE recovery MUST still be None (did not advance mid-run!)
                cur_mid = await app.state.cursor_repository.get_by_pipeline_id(p_idem["id"])
                assert cur_mid is None or cur_mid.last_committed_cursor is None

                # Recover interrupted idempotent run -> completes remainder & commits cursor=20!
                await app.state.sync_execution_service.recover_interrupted_runs(
                    wait_for_resumed=True
                )
                run_b6_done = await app.state.sync_run_repository.get_by_id(str(run_b6.id))
                assert run_b6_done is not None and run_b6_done.status == "completed"
                cur_after = await app.state.cursor_repository.get_by_pipeline_id(p_idem["id"])
                assert cur_after is not None and cur_after.last_committed_cursor == "20"

                # Boundary 7 (non-idempotent write interrupted before finalization):
                # Must enter intervention_required cleanly WITHOUT unsafe replay!
                p_non_obj = await app.state.pipeline_repository.get_by_id(p_non["id"])
                assert p_non_obj is not None
                prep_non = await app.state.sync_execution_service.validate_pipeline_for_execution(
                    p_non_obj
                )
                run_b7 = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p_non["id"],
                    pipeline_version=p_non_obj.pipelineVersion,
                    mapping_id=str(prep_non.mapping.id),
                    mapping_version=prep_non.mapping.mappingVersion,
                    trigger_type="scheduled",
                    sync_mode="full",
                    write_strategy="insert_only",
                    source_connection_id=src_conn["id"],
                    source_object_key=f"{pg_schema}.src_c",
                    destination_connection_id=dst_conn["id"],
                    destination_object_key=f"{pg_schema}.dst_nonidem",
                    execution_snapshot=prep_non.execution_snapshot,
                    idempotency_mode=prep_non.idempotency.strategy,
                )
                await app.state.sync_run_repository.mark_running(str(run_b7.id))
                await app.state.checkpoint_repository.insert_checkpoint(
                    run_id=str(run_b7.id),
                    pipeline_id=p_non["id"],
                    sequence_no=1,
                    idempotency_key=f"{run_b7.id}:1:non",
                    checkpoint_state="processing",
                    write_outcome="in_flight",
                    source_boundary={
                        "boundaryKind": "keyset",
                        "rowCount": 1,
                        "syncMode": "full",
                        "connectorType": "PostgreSQL",
                        "keyFields": ["id"],
                        "lastKeyValues": [1],
                    },
                    snapshot_fingerprint="b" * 64,
                    rows_extracted=1,
                    rows_transformed=1,
                    idempotency_strategy=prep_non.idempotency.strategy,
                )
                await app.state.sync_execution_service.recover_interrupted_runs(
                    wait_for_resumed=True
                )
                run_b7_after = await app.state.sync_run_repository.get_by_id(str(run_b7.id))
                assert run_b7_after is not None
                assert run_b7_after.status == "intervention_required"

            client.portal.call(_verify_leases_and_boundaries)
            # Ensure zero duplicate destination rows in idempotent table (exactly 2 rows)
            with psycopg.connect(_TEST_DB_URL) as conn:
                cnt = conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_idem").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone()
                assert cnt is not None and cnt[0] == 2
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task11_schedule_mutation_races() -> None:
    """Verify transactional dispatch blocks disabled, deleted, version-changed, & blocked."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    pg_schema = f"t11_race_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_r (id INT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE {sch}.dst_r (id INT PRIMARY KEY, v TEXT NOT NULL);
                INSERT INTO {sch}.src_r (id, v) VALUES (1, 'a');
                """
            ).format(sch=sch)
        )

    settings = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_min_interval_seconds=5,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            assert client.portal is not None
            login_live_test_client(client, app)
            src_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Race Src {pg_schema}"),
            ).json()
            dst_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Race Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{src_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{dst_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            mp = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Race Map {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_r",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_r",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "v",
                            "destinationFieldPath": "v",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            assert client.post(f"/api/v1/mappings/{mp['id']}/validate").status_code == 200

            def _make_ready_pipe(suffix: str) -> str:
                p = client.post(
                    "/api/v1/pipelines",
                    json={
                        "name": f"Race Pipe {suffix} {pg_schema}",
                        "sourceConnectionId": src_c["id"],
                        "sourceObjectKey": f"{pg_schema}.src_r",
                        "destinationConnectionId": dst_c["id"],
                        "destinationObjectKey": f"{pg_schema}.dst_r",
                        "mappingId": mp["id"],
                        "syncMode": "full",
                        "syncConfig": {"batchSize": 10},
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"]},
                    },
                ).json()
                assert (
                    client.post(f"/api/v1/pipelines/{p['id']}/validate").json()["status"] == "ready"
                )
                return str(p["id"])

            async def _claim_one_for_pipe(pid: str, t_utc: datetime) -> tuple[Any, str]:
                from app.services.scheduling.calculator import evaluate_due_schedule

                await app.state.schedule_repository.poll_and_materialize_due_schedules(
                    now_utc=t_utc,
                    batch_limit=20,
                    evaluator=lambda s: evaluate_due_schedule(
                        schedule_type=s.scheduleType,
                        interval_value=s.intervalValue,
                        interval_unit=s.intervalUnit,
                        cron_expression=s.cronExpression,
                        timezone_name=s.timezone,
                        start_at=s.startAt,
                        due_next_run_at=s.nextRunAt,  # type: ignore[arg-type]
                        misfire_policy=s.misfirePolicy,
                        now_utc=t_utc,
                    ),
                )
                claims = await app.state.schedule_repository.claim_pending_jobs(
                    now_utc=t_utc, limit=20, lease_seconds=60
                )
                for j, cid in claims:
                    if str(j.pipelineId) == pid:
                        return j, cid
                raise AssertionError(f"Expected claimed job for pipeline {pid}")

            svc = app.state.scheduler_service

            async def _process(job: Any, cid: str) -> str:
                return await svc._process_claimed_job(job, claim_id=cid)

            # Race 1: Disable schedule AFTER claim, BEFORE dispatch
            p1 = _make_ready_pipe("disable_sched")
            sc1 = client.post(
                f"/api/v1/pipelines/{p1}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            j1, c1 = client.portal.call(
                _claim_one_for_pipe,
                p1,
                datetime.fromisoformat(sc1["nextRunAt"]) + timedelta(seconds=1),
            )
            client.post(f"/api/v1/pipelines/{p1}/schedule/disable", json={})
            res1 = client.portal.call(_process, j1, c1)
            assert res1 == "cancelled"
            assert client.get(f"/api/v1/pipelines/{p1}/runs").json()["total"] == 0

            # Race 2: Delete schedule AFTER claim -> cancelled job preserved cleanly
            p2 = _make_ready_pipe("delete_sched")
            sc2 = client.post(
                f"/api/v1/pipelines/{p2}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            j2, c2 = client.portal.call(
                _claim_one_for_pipe,
                p2,
                datetime.fromisoformat(sc2["nextRunAt"]) + timedelta(seconds=1),
            )
            client.delete(f"/api/v1/pipelines/{p2}/schedule")
            res2 = client.portal.call(_process, j2, c2)
            assert res2 == "cancelled"
            hist2 = client.get(f"/api/v1/pipelines/{p2}/schedule/history").json()
            assert hist2["total"] == 1 and hist2["items"][0]["jobStatus"] == "cancelled"

            # Race 3: Update schedule version (v1 -> v2) AFTER v1 claim
            p3 = _make_ready_pipe("upd_sched_ver")
            sc3 = client.post(
                f"/api/v1/pipelines/{p3}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            j3, c3 = client.portal.call(
                _claim_one_for_pipe,
                p3,
                datetime.fromisoformat(sc3["nextRunAt"]) + timedelta(seconds=1),
            )
            client.put(
                f"/api/v1/pipelines/{p3}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 2,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                    "expectedVersion": 1,
                },
            )
            res3 = client.portal.call(_process, j3, c3)
            assert res3 == "cancelled"

            # Race 4: Archive pipeline AFTER claim -> skipped & auto-disables schedule
            p4 = _make_ready_pipe("archive_pipe")
            sc4 = client.post(
                f"/api/v1/pipelines/{p4}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            j4, c4 = client.portal.call(
                _claim_one_for_pipe,
                p4,
                datetime.fromisoformat(sc4["nextRunAt"]) + timedelta(seconds=1),
            )
            p4_ver = client.get(f"/api/v1/pipelines/{p4}").json()["pipelineVersion"]
            client.post(f"/api/v1/pipelines/{p4}/archive", json={"expectedVersion": p4_ver})
            res4 = client.portal.call(_process, j4, c4)
            assert res4 == "cancelled"
            assert client.get(f"/api/v1/pipelines/{p4}/schedule").json()["isEnabled"] is False
            assert client.get(f"/api/v1/pipelines/{p4}/runs").json()["total"] == 0

            # Race 5: Start manual run AFTER claim, BEFORE atomic_dispatch_run -> overlap skip
            p5 = _make_ready_pipe("manual_race")
            sc5 = client.post(
                f"/api/v1/pipelines/{p5}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                    "misfirePolicy": "skip_missed",
                },
            ).json()
            j5, c5 = client.portal.call(
                _claim_one_for_pipe,
                p5,
                datetime.fromisoformat(sc5["nextRunAt"]) + timedelta(seconds=1),
            )
            # Trigger active manual run AFTER job was claimed
            man_run = client.post(
                f"/api/v1/pipelines/{p5}/runs",
                json={"waitForCompletion": True},
            )
            assert man_run.status_code == 202

            # Seed an active blocker directly before calling atomic_dispatch_run path
            async def _run_manual_race_dispatch() -> str:
                p5_obj = await app.state.pipeline_repository.get_by_id(p5)
                assert p5_obj is not None
                blocker = await app.state.sync_run_repository.create_pending_run(
                    pipeline_id=p5,
                    pipeline_version=p5_obj.pipelineVersion,
                    mapping_id=mp["id"],
                    mapping_version=1,
                    trigger_type="manual",
                    sync_mode="full",
                    write_strategy="upsert",
                    source_connection_id=src_c["id"],
                    source_object_key=f"{pg_schema}.src_r",
                    destination_connection_id=dst_c["id"],
                    destination_object_key=f"{pg_schema}.dst_r",
                    execution_snapshot={
                        "sourceConnectorType": "PostgreSQL",
                        "destinationConnectorType": "PostgreSQL",
                    },
                )
                try:
                    return await svc._process_claimed_job(j5, claim_id=c5)
                finally:
                    await app.state.sync_run_repository.finalize_run(
                        str(blocker.id),
                        status="cancelled",
                        counters=SyncRunCounters(),
                        duration_ms=1,
                    )

            res5 = client.portal.call(_run_manual_race_dispatch)
            assert res5 == "skipped"
            assert (
                client.get(f"/api/v1/pipelines/{p5}/schedule").json()["skippedOccurrenceCount"] >= 1
            )
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(
    not _TEST_DB_URL or not _TEST_MONGO_URI,
    reason="DATABRIDGE_TEST_DATABASE_URL and DATABRIDGE_TEST_MONGO_URI are required.",
)
def test_live_connectors_task11_pg_and_mongo_full_and_incremental_plus_blocked() -> None:
    """Explicitly test all 4 live scheduled flows (PG/Mongo full+inc) + unsupported connectors."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    tag = uuid.uuid4().hex[:8]
    pg_schema = f"t11_conn_{tag}"
    mongo_db_name = f"databridge_t11_conn_{tag}"
    mongo_parsed = urlsplit(_TEST_MONGO_URI)
    mongo_host = mongo_parsed.hostname or "127.0.0.1"
    mongo_port = mongo_parsed.port or 27017

    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.pg_src (
                    id INT PRIMARY KEY,
                    code TEXT NOT NULL,
                    seq INT NOT NULL
                );
                CREATE TABLE {sch}.pg_dst_full (id INT PRIMARY KEY, code TEXT NOT NULL);
                CREATE TABLE {sch}.pg_dst_inc (id INT PRIMARY KEY, code TEXT NOT NULL);
                CREATE TABLE {sch}.pg_dst_from_mongo (id INT PRIMARY KEY, code TEXT NOT NULL);
                INSERT INTO {sch}.pg_src (id, code, seq) VALUES (1, 'pg-1', 10), (2, 'pg-2', 20);
                """
            ).format(sch=sch)
        )

    mongo_client: pymongo.MongoClient[dict[str, Any]] = pymongo.MongoClient(_TEST_MONGO_URI)
    try:
        mdb = mongo_client[mongo_db_name]
        mdb["mongo_dst_full"].insert_one({"_id": 999, "code": "seed"})
        mdb["mongo_src_inc"].insert_many(
            [
                {"_id": 1, "code": "m-1", "seq": 100},
                {"_id": 2, "code": "m-2", "seq": 200},
            ]
        )

        settings = Settings(
            database_url=_TEST_DB_URL,  # type: ignore[arg-type]
            credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
            credential_active_key_id="v1",
            scheduler_enabled=False,
            scheduler_min_interval_seconds=5,
        )
        app = create_app(settings)
        with TestClient(app) as client:
            assert client.portal is not None
            login_live_test_client(client, app)
            pg_conn = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Conn PG {tag}"),
            ).json()
            mongo_conn = client.post(
                "/api/v1/connections",
                json={
                    "name": f"Conn Mongo {tag}",
                    "connectorType": "MongoDB",
                    "config": {
                        "uri": f"mongodb://{mongo_host}:{mongo_port}/{mongo_db_name}",
                        "database": mongo_db_name,
                    },
                },
            ).json()
            client.post(
                f"/api/v1/connections/{pg_conn['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(f"/api/v1/connections/{mongo_conn['id']}/discover")
            mdb["mongo_dst_full"].delete_many({})

            def _setup_pipeline(
                name: str,
                src_cid: str,
                src_obj: str,
                dst_cid: str,
                dst_obj: str,
                dst_id_field: str,
                sync_mode: str,
                cursor_field: str | None = None,
            ) -> str:
                mp = client.post(
                    "/api/v1/mappings",
                    json={
                        "name": f"Map {name}",
                        "sourceConnectionId": src_cid,
                        "sourceObjectKey": src_obj,
                        "destinationConnectionId": dst_cid,
                        "destinationObjectKey": dst_obj,
                        "rules": [
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "_id" if src_obj == "mongo_src_inc" else "id",
                                "destinationFieldPath": dst_id_field,
                                "ordinalPosition": 1,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "code",
                                "destinationFieldPath": "code",
                                "ordinalPosition": 2,
                            },
                        ],
                    },
                ).json()
                assert client.post(f"/api/v1/mappings/{mp['id']}/validate").status_code == 200
                sync_cfg: dict[str, Any] = {"batchSize": 50}
                if sync_mode == "incremental" and cursor_field:
                    sync_cfg["cursorFieldPath"] = cursor_field
                    sync_cfg["cursorStrategy"] = "monotonic_id"
                p = client.post(
                    "/api/v1/pipelines",
                    json={
                        "name": name,
                        "sourceConnectionId": src_cid,
                        "sourceObjectKey": src_obj,
                        "destinationConnectionId": dst_cid,
                        "destinationObjectKey": dst_obj,
                        "mappingId": mp["id"],
                        "syncMode": sync_mode,
                        "syncConfig": sync_cfg,
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": [dst_id_field]},
                    },
                ).json()
                assert (
                    client.post(f"/api/v1/pipelines/{p['id']}/validate").json()["status"] == "ready"
                )
                return str(p["id"])

            p_pg_full = _setup_pipeline(
                f"PG Full {tag}",
                pg_conn["id"],
                f"{pg_schema}.pg_src",
                pg_conn["id"],
                f"{pg_schema}.pg_dst_full",
                "id",
                "full",
            )
            p_pg_inc = _setup_pipeline(
                f"PG Inc {tag}",
                pg_conn["id"],
                f"{pg_schema}.pg_src",
                pg_conn["id"],
                f"{pg_schema}.pg_dst_inc",
                "id",
                "incremental",
                "seq",
            )
            p_mongo_full = _setup_pipeline(
                f"Mongo Full {tag}",
                pg_conn["id"],
                f"{pg_schema}.pg_src",
                mongo_conn["id"],
                "mongo_dst_full",
                "_id",
                "full",
            )
            p_mongo_inc = _setup_pipeline(
                f"Mongo Inc {tag}",
                mongo_conn["id"],
                "mongo_src_inc",
                pg_conn["id"],
                f"{pg_schema}.pg_dst_from_mongo",
                "id",
                "incremental",
                "seq",
            )

            due_times: list[datetime] = []
            for pid in (p_pg_full, p_pg_inc, p_mongo_full, p_mongo_inc):
                sc = client.post(
                    f"/api/v1/pipelines/{pid}/schedule",
                    json={
                        "scheduleType": "interval",
                        "intervalValue": 1,
                        "intervalUnit": "minutes",
                        "timezone": "UTC",
                        "isEnabled": True,
                        "misfirePolicy": "skip_missed",
                    },
                ).json()
                due_times.append(datetime.fromisoformat(sc["nextRunAt"]))

            t_tick1 = max(due_times) + timedelta(seconds=2)

            async def _tick(t_utc: datetime) -> None:
                await app.state.scheduler_service.run_once(now_utc=t_utc)
                while app.state.sync_execution_service._active_tasks:
                    tasks = list(app.state.sync_execution_service._active_tasks.values())
                    await asyncio.gather(*tasks, return_exceptions=True)

            client.portal.call(_tick, t_tick1)

            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.pg_dst_full").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (2,)
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.pg_dst_inc").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (2,)
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.pg_dst_from_mongo").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (2,)
            assert mdb["mongo_dst_full"].count_documents({}) == 2
            assert (
                client.get(f"/api/v1/pipelines/{p_pg_inc}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "20"
            )
            assert (
                client.get(f"/api/v1/pipelines/{p_mongo_inc}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "200"
            )

            # Mutate both PG & Mongo sources -> fire Tick 2 and confirm incremental progression
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {sch}.pg_src (id, code, seq) VALUES (3, 'pg-3', 30)"
                    ).format(sch=sql.Identifier(pg_schema))
                )
            mdb["mongo_src_inc"].insert_one({"_id": 3, "code": "m-3", "seq": 300})

            client.portal.call(_tick, t_tick1 + timedelta(minutes=1))
            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.pg_dst_inc").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (3,)
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.pg_dst_from_mongo").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (3,)
            assert (
                client.get(f"/api/v1/pipelines/{p_pg_inc}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "30"
            )
            assert (
                client.get(f"/api/v1/pipelines/{p_mongo_inc}").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                == "300"
            )

            # Explicit capability restriction verification: MySQL, REST API, CSV, JSON blocked
            caps = {
                c["connectorType"]: c
                for c in client.get("/api/v1/pipelines/capabilities").json()["items"]
            }
            for blocked_type in ("MySQL", "REST API", "CSV", "JSON"):
                assert caps[blocked_type]["executionImplemented"] is False
                assert caps[blocked_type]["incrementalExecutionImplemented"] is False
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        mongo_client.drop_database(mongo_db_name)
        mongo_client.close()
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_lease_renewal_stale_fence_and_recovery_admission() -> None:
    """Verify independent lease renewal, stale-owner write/cursor fence, and recovery caps."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    pg_schema = f"t12_lease_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_empty (
                    id INT PRIMARY KEY,
                    amount NUMERIC(12,2) NULL
                );
                CREATE TABLE {sch}.dst_empty (
                    id INT PRIMARY KEY,
                    amount NUMERIC(12,2) NULL
                );
                CREATE TABLE {sch}.src_items (
                    id INT PRIMARY KEY,
                    amount NUMERIC(12,2) NULL,
                    note TEXT NULL,
                    seq INT NOT NULL
                );
                CREATE TABLE {sch}.dst_items (
                    id INT PRIMARY KEY,
                    amount NUMERIC(12,2) NULL,
                    note TEXT NULL
                );
                INSERT INTO {sch}.src_items (id, amount, note, seq) VALUES
                    (1, 12345.67, NULL, 10),
                    (2, 99.05, 'second', 20);
                """
            ).format(sch=sch)
        )

    real_pg = PostgresSourceExtractor()
    delay_mode = {"mode": "none"}  # "renew" or "expire_before_batch2"

    class _ControlledPgExtractor:
        connector_type = "PostgreSQL"

        async def extract_batches(
            self, ctx: ExtractorContext
        ) -> AsyncIterator[list[dict[str, Any]]]:
            if delay_mode["mode"] == "renew":
                await asyncio.sleep(2.3)
            async for b_idx, batch in enumerate_async(real_pg.extract_batches(ctx)):
                if delay_mode["mode"] == "expire_before_batch2" and b_idx == 1:
                    with psycopg.connect(_TEST_DB_URL, autocommit=True) as c2:
                        c2.execute(
                            "UPDATE sync_runs "
                            "SET recovery_lease_expires_at = NOW() - INTERVAL '10 seconds' "
                            "WHERE id = %s",
                            (ctx.run_id,),
                        )
                    await asyncio.sleep(0.05)
                yield batch

    async def enumerate_async(
        it: AsyncIterator[list[dict[str, Any]]],
    ) -> AsyncIterator[tuple[int, list[dict[str, Any]]]]:
        idx = 0
        async for item in it:
            yield idx, item
            idx += 1

    from app.services.execution.extractors import MongoSourceExtractor, MysqlSourceExtractor

    settings = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_max_concurrent_executions=1,
    )
    app = create_app(
        settings,
        extractor_registry=ExtractorRegistry(
            extractors={
                "PostgreSQL": _ControlledPgExtractor(),  # type: ignore[dict-item]
                "MySQL": MysqlSourceExtractor(),
                "MongoDB": MongoSourceExtractor(),
            }
        ),
    )
    app.state.sync_execution_service._active_lease_seconds = 2
    app.state.sync_execution_service._lease_renewal_interval_seconds = 0.35

    try:
        with TestClient(app) as client:
            assert client.portal is not None
            login_live_test_client(client, app)
            src_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T12 Src {pg_schema}"),
            ).json()
            dst_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"T12 Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{src_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{dst_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )

            # 1. Empty dataset + nullable Decimal precision preservation
            m_empty = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Map Empty {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_empty",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_empty",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "amount",
                            "destinationFieldPath": "amount",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{m_empty['id']}/validate")
            p_empty = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Pipe Empty {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_empty",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_empty",
                    "mappingId": m_empty["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 10},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{p_empty['id']}/validate")
            r_empty = client.post(
                f"/api/v1/pipelines/{p_empty['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_empty["status"] == "completed"
            assert r_empty["counters"]["rowsExtracted"] == 0

            # 2. Independent lease renewal across 2.3s extraction (> 2s lease TTL)
            m_items = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Map Items {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_items",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_items",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "amount",
                            "destinationFieldPath": "amount",
                            "ordinalPosition": 2,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "note",
                            "destinationFieldPath": "note",
                            "ordinalPosition": 3,
                        },
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{m_items['id']}/validate")
            p_items = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Pipe Items {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_items",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_items",
                    "mappingId": m_items["id"],
                    "syncMode": "incremental",
                    "syncConfig": {
                        "batchSize": 1,
                        "cursorStrategy": "monotonic_id",
                        "cursorFieldPath": "seq",
                    },
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{p_items['id']}/validate")

            delay_mode["mode"] = "renew"
            r_slow = client.post(
                f"/api/v1/pipelines/{p_items['id']}/runs",
                json={"waitForCompletion": False},
            ).json()
            assert r_slow["status"] in ("pending", "running")

            # Sibling startup recovery mid-flight MUST NOT claim or disturb live renewed run!
            async def _midflight_check() -> int:
                await asyncio.sleep(1.3)
                recovered = await app.state.sync_execution_service.recover_interrupted_runs()
                assert recovered == 0
                # Also verify recovery_run refuses when global cap=1 is saturated!
                task = app.state.sync_execution_service._active_tasks.get(r_slow["id"])
                if task is not None:
                    await task
                return recovered

            assert client.portal.call(_midflight_check) == 0
            r_slow_done = client.get(f"/api/v1/runs/{r_slow['id']}").json()
            assert r_slow_done["status"] == "completed"
            assert r_slow_done["cursorAfter"] == "20"
            with psycopg.connect(_TEST_DB_URL) as conn:
                rows = conn.execute(
                    sql.SQL("SELECT id, amount, note FROM {sch}.dst_items ORDER BY id").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchall()
                assert rows == [(1, Decimal("12345.67"), None), (2, Decimal("99.05"), "second")]

            # 3. Reset destination + cursor -> expire lease mid-run -> stale worker MUST stop
            # before writing batch 2, committing checkpoint 2, or advancing cursor!
            client.post(f"/api/v1/pipelines/{p_items['id']}/cursor/reset", json={})
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    sql.SQL("TRUNCATE TABLE {sch}.dst_items").format(sch=sql.Identifier(pg_schema))
                )
            delay_mode["mode"] = "expire_before_batch2"
            r_exp = client.post(
                f"/api/v1/pipelines/{p_items['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            # Run must NOT be completed (still 'running' in DB with expired lease awaiting recovery)
            assert r_exp["status"] == "running"
            assert (
                client.get(f"/api/v1/pipelines/{p_items['id']}/cursor").json()["cursorState"][
                    "lastCommittedCursor"
                ]
                is None
            )
            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_items").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (1,)

            # 4. Global concurrency bound on manual recovery_run (cap=1):
            delay_mode["mode"] = "renew"
            # Mark r_exp intervention_required while p_empty occupies cap=1, then resume!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    "UPDATE sync_runs SET status = 'intervention_required', "
                    "recovery_claim_id = NULL, recovery_lease_expires_at = NULL WHERE id = %s",
                    (r_exp["id"],),
                )
            # Trigger slow empty run occupying global slot 1/1
            slow_blocker = client.post(
                f"/api/v1/pipelines/{p_empty['id']}/runs",
                json={"waitForCompletion": False},
            ).json()
            assert slow_blocker["status"] in ("pending", "running")
            blocked_rec = client.post(
                f"/api/v1/runs/{r_exp['id']}/recover",
                json={"action": "resume"},
            )
            assert blocked_rec.status_code == 409
            assert blocked_rec.json()["errorCode"] == "GLOBAL_CONCURRENCY_LIMIT_REACHED"

            # Drain slow blocker, then resume r_exp cleanly -> completes without double-counting!
            async def _drain() -> None:
                while app.state.sync_execution_service._active_tasks:
                    tasks = list(app.state.sync_execution_service._active_tasks.values())
                    await asyncio.gather(*tasks, return_exceptions=True)

            client.portal.call(_drain)
            delay_mode["mode"] = "none"
            resumed = client.post(
                f"/api/v1/runs/{r_exp['id']}/recover",
                json={"action": "resume", "waitForCompletion": True},
            )
            assert resumed.status_code == 202
            res_body = resumed.json()
            assert res_body["status"] == "completed"
            assert res_body["counters"]["rowsInserted"] + res_body["counters"]["rowsUpdated"] == 2
            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_items").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (2,)
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_multiprocess_execution_and_sigkill_recovery() -> None:
    """Verify two separate OS processes sharing PostgreSQL 16 obey leases & SIGKILL recovery."""
    _apply_all_migrations(_TEST_DB_URL)
    _cleanup_residual_test_runs(_TEST_DB_URL)

    pg_schema = f"t12_mp_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        sch = sql.Identifier(pg_schema)
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sch))
        conn.execute(
            sql.SQL(
                """
                CREATE TABLE {sch}.src_mp (id INT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE {sch}.dst_mp (id INT PRIMARY KEY, v TEXT NOT NULL);
                INSERT INTO {sch}.src_mp (id, v) VALUES (1, 'r1'), (2, 'r2'), (3, 'r3');
                """
            ).format(sch=sch)
        )

    settings = Settings(
        database_url=_TEST_DB_URL,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            src_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"MP Src {pg_schema}"),
            ).json()
            dst_c = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"MP Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{src_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{dst_c['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            mp = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"MP Map {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_mp",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_mp",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "v",
                            "destinationFieldPath": "v",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{mp['id']}/validate")
            pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"MP Pipe {pg_schema}",
                    "sourceConnectionId": src_c["id"],
                    "sourceObjectKey": f"{pg_schema}.src_mp",
                    "destinationConnectionId": dst_c["id"],
                    "destinationObjectKey": f"{pg_schema}.dst_mp",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{pipe['id']}/validate")

        api_dir = Path(__file__).resolve().parents[1]
        worker1_code = f"""
import asyncio, json, uuid
from app.core.config import Settings
from app.main import create_app
from app.services.execution.extractors import (
    ExtractorContext,
    ExtractorRegistry,
    MongoSourceExtractor,
    MysqlSourceExtractor,
    PostgresSourceExtractor,
)
from app.schemas.sync_runs import TriggerRunRequest

class _SlowMidRunExtractor:
    connector_type = "PostgreSQL"
    def __init__(self):
        self.inner = PostgresSourceExtractor()
    async def extract_batches(self, ctx: ExtractorContext):
        i = 0
        async for b in self.inner.extract_batches(ctx):
            if i == 1:
                print("BATCH1_COMMITTED:" + ctx.run_id, flush=True)
                await asyncio.sleep(30)
            i += 1
            yield b

async def main():
    s = Settings(
        database_url={_TEST_DB_URL!r},
        credential_encryption_keys={json.dumps({"v1": _TEST_MASTER_KEY_B64})!r},
        credential_active_key_id="v1",
        scheduler_enabled=False,
        scheduler_max_concurrent_executions=2,
    )
    app = create_app(
        s,
        extractor_registry=ExtractorRegistry(
            extractors={{
                "PostgreSQL": _SlowMidRunExtractor(),
                "MySQL": MysqlSourceExtractor(),
                "MongoDB": MongoSourceExtractor(),
            }}
        ),
    )
    await app.state.database_manager.startup()
    await app.state.sync_run_repository.register_worker_instance(
        app.state.sync_execution_service._instance_id, host_label="proc1", lease_seconds=60
    )
    await app.state.sync_execution_service.trigger_run(
        {pipe["id"]!r}, TriggerRunRequest(waitForCompletion=False)
    )
    await asyncio.sleep(30)

asyncio.run(main())
"""
        proc1 = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", worker1_code],
            cwd=str(api_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        run_id = ""
        try:
            assert proc1.stdout is not None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                line = proc1.stdout.readline().strip()
                if line.startswith("BATCH1_COMMITTED:"):
                    run_id = line.split(":", 1)[1]
                    break
            assert run_id, (
                "Process 1 failed to signal batch1: "
                f"stderr={proc1.stderr.read() if proc1.stderr else ''}"
            )

            # Separate Process 2 startup while Process 1 holds valid active lease -> recovers 0!
            worker2_probe = f"""
import asyncio
from app.core.config import Settings
from app.main import create_app

async def main():
    s = Settings(
        database_url={_TEST_DB_URL!r},
        credential_encryption_keys={json.dumps({"v1": _TEST_MASTER_KEY_B64})!r},
        credential_active_key_id="v1",
        scheduler_enabled=False,
    )
    app = create_app(s)
    await app.state.database_manager.startup()
    rec = await app.state.sync_execution_service.recover_interrupted_runs(wait_for_resumed=True)
    print("PROC2_RECOVERED:" + str(rec), flush=True)
    await app.state.database_manager.shutdown()

asyncio.run(main())
"""
            p2_probe = subprocess.run(  # noqa: S603
                [sys.executable, "-c", worker2_probe],
                cwd=str(api_dir),
                capture_output=True,
                text=True,
                check=True,
            )
            assert "PROC2_RECOVERED:0" in p2_probe.stdout

            # Abrupt SIGKILL Process 1 -> expire lease -> Process 2 recovers & completes!
            os.kill(proc1.pid, signal.SIGKILL)
            proc1.wait(timeout=5)
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(
                    "UPDATE sync_runs "
                    "SET recovery_lease_expires_at = NOW() - INTERVAL '10 seconds' "
                    "WHERE id = %s",
                    (run_id,),
                )
            p2_takeover = subprocess.run(  # noqa: S603
                [sys.executable, "-c", worker2_probe],
                cwd=str(api_dir),
                capture_output=True,
                text=True,
                check=True,
            )
            assert "PROC2_RECOVERED:1" in p2_takeover.stdout

            with psycopg.connect(_TEST_DB_URL) as conn:
                row_r = conn.execute(
                    "SELECT status, rows_inserted + rows_updated FROM sync_runs WHERE id = %s",
                    (run_id,),
                ).fetchone()
                assert row_r == ("completed", 3)
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst_mp").format(
                        sch=sql.Identifier(pg_schema)
                    )
                ).fetchone() == (3,)
        finally:
            if proc1.poll() is None:
                os.kill(proc1.pid, signal.SIGKILL)
                proc1.wait(timeout=5)
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_migrations_and_backup_restore(tmp_path: Path) -> None:
    """Verify concurrent migrations, pg_dump backup, and pg_restore credential decryption."""
    parsed = urlsplit(_TEST_DB_URL)
    admin_url = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    tag = uuid.uuid4().hex[:8]
    db_a = f"db_t12_src_{tag}"
    db_b = f"db_t12_rst_{tag}"
    url_a = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_a}", parsed.query, ""))
    url_b = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_b}", parsed.query, ""))
    repo_root = Path(__file__).resolve().parents[3]
    dump_file = tmp_path / f"databridge_t12_{tag}.dump"
    bash_bin = shutil.which("bash") or "/bin/bash"

    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_a)))
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_b)))

    try:
        # 1. Concurrent migrations on empty db_a under MIGRATION_ADVISORY_LOCK_KEY
        async def _concurrent_migrate() -> None:
            s = Settings(database_url=url_a)  # type: ignore[arg-type]
            m1, m2 = DatabaseManager(s), DatabaseManager(s)
            await asyncio.gather(m1.startup(), m2.startup())
            try:
                r1, r2 = MigrationRunner(m1), MigrationRunner(m2)
                res1, res2 = await asyncio.gather(r1.apply_pending(), r2.apply_pending())
                assert len(res1) + len(res2) == 13
                st = await r1.status()
                assert st.current_version == "0013"
            finally:
                await asyncio.gather(m1.shutdown(), m2.shutdown())

        asyncio.run(_concurrent_migrate())

        # 2. Seed tables & metadata (encrypted creds, discovery, mapping, pipeline, run, schedule)
        with psycopg.connect(url_a, autocommit=True) as conn_a:
            conn_a.execute("CREATE SCHEMA t12_bk")
            conn_a.execute("CREATE TABLE t12_bk.s (id INT PRIMARY KEY, v TEXT)")
            conn_a.execute("CREATE TABLE t12_bk.d (id INT PRIMARY KEY, v TEXT)")
            conn_a.execute("INSERT INTO t12_bk.s (id, v) VALUES (1, 'ok')")

        app_a = create_app(
            Settings(
                database_url=url_a,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
            )
        )
        with TestClient(app_a) as client_a:
            login_live_test_client(client_a, app_a)
            c_src = client_a.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(url_a, "Backup Src PG"),
            ).json()
            c_dst = client_a.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(url_a, "Backup Dst PG"),
            ).json()
            client_a.post(
                f"/api/v1/connections/{c_src['id']}/discover",
                json={"options": {"includeSchemas": ["t12_bk"]}},
            )
            client_a.post(
                f"/api/v1/connections/{c_dst['id']}/discover",
                json={"options": {"includeSchemas": ["t12_bk"]}},
            )
            mp = client_a.post(
                "/api/v1/mappings",
                json={
                    "name": "Backup Map",
                    "sourceConnectionId": c_src["id"],
                    "sourceObjectKey": "t12_bk.s",
                    "destinationConnectionId": c_dst["id"],
                    "destinationObjectKey": "t12_bk.d",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "v",
                            "destinationFieldPath": "v",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client_a.post(f"/api/v1/mappings/{mp['id']}/validate")
            pipe = client_a.post(
                "/api/v1/pipelines",
                json={
                    "name": "Backup Pipe",
                    "sourceConnectionId": c_src["id"],
                    "sourceObjectKey": "t12_bk.s",
                    "destinationConnectionId": c_dst["id"],
                    "destinationObjectKey": "t12_bk.d",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 10},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            client_a.post(f"/api/v1/pipelines/{pipe['id']}/validate")
            run1 = client_a.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert run1["status"] == "completed"
            client_a.post(
                f"/api/v1/pipelines/{pipe['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 5,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                },
            )

        # 3. Backup metadata using repository script, then restore into db_b safely
        subprocess.run(  # noqa: S603
            [bash_bin, str(repo_root / "scripts" / "backup_metadata.sh"), str(dump_file)],
            env={**os.environ, "DATABASE_URL": url_a},
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(  # noqa: S603
            [
                bash_bin,
                str(repo_root / "scripts" / "restore_metadata.sh"),
                str(dump_file),
                "--yes-restore",
            ],
            env={**os.environ, "DATABASE_URL": url_b, "SCHEDULER_ENABLED": "false"},
            check=True,
            capture_output=True,
            text=True,
        )

        # 4. Boot API against restored db_b with SCHEDULER_ENABLED=false & verify decryption!
        app_b = create_app(
            Settings(
                database_url=url_b,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
            )
        )
        with TestClient(app_b) as client_b:
            login_live_test_client(client_b, app_b)
            assert client_b.get(f"/api/v1/pipelines/{pipe['id']}").status_code == 200
            assert client_b.get(f"/api/v1/runs/{run1['id']}/logs").json()["total"] >= 1
            assert client_b.get(f"/api/v1/pipelines/{pipe['id']}/schedule").status_code == 200
            # Verify restored credentials decrypt cleanly and connect to external target
            test_saved = client_b.post(f"/api/v1/connections/{c_src['id']}/test")
            assert test_saved.status_code == 200
            assert test_saved.json()["status"] == "connected"
    finally:
        dump_file.unlink(missing_ok=True)
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname IN (%s, %s) AND pid <> pg_backend_pid()",
                (db_a, db_b),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_a))
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_b))
            )


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_restore_safety_and_startup_isolation(tmp_path: Path) -> None:
    """Verify restore blocks live DBs, halts restored running/pending runs, and prevents writes."""
    parsed = urlsplit(_TEST_DB_URL)
    admin_url = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    tag = uuid.uuid4().hex[:8]
    db_src = f"db_t12_rs_a_{tag}"
    db_dst = f"db_t12_rs_b_{tag}"
    url_src = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_src}", parsed.query, ""))
    url_dst = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_dst}", parsed.query, ""))
    repo_root = Path(__file__).resolve().parents[3]
    dump_file = tmp_path / f"databridge_rs_{tag}.dump"
    bash_bin = shutil.which("bash") or "/bin/bash"

    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_src)))
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_dst)))

    try:
        _apply_all_migrations(url_src)
        with psycopg.connect(url_src, autocommit=True) as conn:
            conn.execute(
                "CREATE SCHEMA t12_rs;"
                "CREATE TABLE t12_rs.s (id INT PRIMARY KEY, v TEXT);"
                "CREATE TABLE t12_rs.d (id INT PRIMARY KEY, v TEXT);"
                "INSERT INTO t12_rs.s VALUES (1, 'row1'), (2, 'row2');"
            )

        app_a = create_app(
            Settings(
                database_url=url_src,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
            )
        )
        with TestClient(app_a) as client_a:
            login_live_test_client(client_a, app_a)
            c_src = client_a.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(url_src, "RS Src PG"),
            ).json()
            c_dst = client_a.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(url_src, "RS Dst PG"),
            ).json()
            client_a.post(
                f"/api/v1/connections/{c_src['id']}/discover",
                json={"options": {"includeSchemas": ["t12_rs"]}},
            )
            client_a.post(
                f"/api/v1/connections/{c_dst['id']}/discover",
                json={"options": {"includeSchemas": ["t12_rs"]}},
            )
            mp = client_a.post(
                "/api/v1/mappings",
                json={
                    "name": "RS Map",
                    "sourceConnectionId": c_src["id"],
                    "sourceObjectKey": "t12_rs.s",
                    "destinationConnectionId": c_dst["id"],
                    "destinationObjectKey": "t12_rs.d",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "v",
                            "destinationFieldPath": "v",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client_a.post(f"/api/v1/mappings/{mp['id']}/validate")
            pipe = client_a.post(
                "/api/v1/pipelines",
                json={
                    "name": "RS Pipe",
                    "sourceConnectionId": c_src["id"],
                    "sourceObjectKey": "t12_rs.s",
                    "destinationConnectionId": c_dst["id"],
                    "destinationObjectKey": "t12_rs.d",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            client_a.post(f"/api/v1/pipelines/{pipe['id']}/validate")
            run_done = client_a.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert run_done["status"] == "completed"
            client_a.post(
                f"/api/v1/pipelines/{pipe['id']}/schedule",
                json={
                    "scheduleType": "interval",
                    "intervalValue": 1,
                    "intervalUnit": "minutes",
                    "timezone": "UTC",
                    "isEnabled": True,
                },
            )

            pipe2 = client_a.post(
                "/api/v1/pipelines",
                json={
                    "name": "RS Pipe Pending",
                    "sourceConnectionId": c_src["id"],
                    "sourceObjectKey": "t12_rs.s",
                    "destinationConnectionId": c_dst["id"],
                    "destinationObjectKey": "t12_rs.d",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            client_a.post(f"/api/v1/pipelines/{pipe2['id']}/validate")

        # Simulate interrupted live state captured in backup (pending + running w/ in-flight cp)
        running_id = str(uuid.uuid4())
        pending_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())
        with psycopg.connect(url_src, autocommit=True) as conn:
            conn.execute("TRUNCATE TABLE t12_rs.d;")
            conn.execute("INSERT INTO t12_rs.d VALUES (1, 'row1');")
            snap = conn.execute(
                "SELECT execution_snapshot FROM sync_runs WHERE id = %s",
                (run_done["id"],),
            ).fetchone()
            assert snap is not None
            snap_json = json.dumps(snap[0])
            for rid, pid, st in (
                (running_id, pipe["id"], "running"),
                (pending_id, pipe2["id"], "pending"),
            ):
                conn.execute(
                    """
                    INSERT INTO sync_runs (
                        id, pipeline_id, pipeline_version, mapping_id, mapping_version,
                        trigger_type, sync_mode, write_strategy,
                        source_connection_id, source_object_key,
                        destination_connection_id, destination_object_key,
                        execution_snapshot, status, rows_extracted, rows_transformed,
                        rows_inserted, batches_completed, started_at
                    )
                    VALUES (
                        %s, %s, 1, %s, 1,
                        'manual', 'full', 'upsert',
                        %s, 't12_rs.s',
                        %s, 't12_rs.d',
                        %s::jsonb, %s, 1, 1, 1, 1, NOW()
                    )
                    """,
                    (rid, pid, mp["id"], c_src["id"], c_dst["id"], snap_json, st),
                )
            fp_row = conn.execute(
                "SELECT snapshot_fingerprint FROM sync_checkpoints WHERE run_id = %s LIMIT 1",
                (run_done["id"],),
            ).fetchone()
            assert fp_row is not None
            fp_val = str(fp_row[0])
            import hashlib

            k1_hash = hashlib.sha256(f"k1_{running_id}".encode()).hexdigest()
            k2_hash = hashlib.sha256(f"k2_{running_id}".encode()).hexdigest()
            conn.execute(
                """
                INSERT INTO sync_checkpoints (
                    id, run_id, pipeline_id, sequence_no, idempotency_key,
                    checkpoint_state, source_boundary, snapshot_fingerprint,
                    rows_extracted, rows_transformed, rows_inserted, write_outcome,
                    idempotency_strategy, committed_at
                )
                VALUES (
                    %s, %s, %s, 1, %s,
                    'committed', '{"lastSeenPk":{"id":1}}'::jsonb, %s,
                    1, 1, 1, 'committed', 'pg_upsert_conflict_key', NOW()
                )
                """,
                (str(uuid.uuid4()), running_id, pipe["id"], k1_hash, fp_val),
            )
            conn.execute(
                """
                INSERT INTO sync_checkpoints (
                    id, run_id, pipeline_id, sequence_no, idempotency_key,
                    checkpoint_state, source_boundary, snapshot_fingerprint,
                    rows_extracted, rows_transformed, rows_inserted, write_outcome,
                    idempotency_strategy
                )
                VALUES (
                    %s, %s, %s, 2, %s,
                    'processing', '{"lastSeenPk":{"id":2}}'::jsonb, %s,
                    1, 1, 0, 'in_flight', 'pg_upsert_conflict_key'
                )
                """,
                (str(uuid.uuid4()), running_id, pipe["id"], k2_hash, fp_val),
            )
            sched_row = conn.execute(
                "SELECT id FROM pipeline_schedules WHERE pipeline_id = %s",
                (pipe["id"],),
            ).fetchone()
            assert sched_row is not None
            conn.execute(
                """
                INSERT INTO scheduled_execution_jobs (
                    id, schedule_id, pipeline_id, schedule_version,
                    scheduled_for, occurrence_key, job_status
                )
                VALUES (%s, %s, %s, 1, NOW(), %s, 'pending')
                """,
                (job_id, str(sched_row[0]), pipe["id"], f"occ_{job_id}"),
            )

        # Backup metadata archive cleanly and ensure encryption secret isn't embedded in dump text
        subprocess.run(  # noqa: S603
            [bash_bin, str(repo_root / "scripts" / "backup_metadata.sh"), str(dump_file)],
            env={**os.environ, "DATABASE_URL": url_src},
            check=True,
            capture_output=True,
            text=True,
        )
        assert _TEST_MASTER_KEY_B64.encode() not in dump_file.read_bytes()

        # 1. Safety refusals: SCHEDULER_ENABLED=true OR active DB connection/worker blocks restore
        bad_sched = subprocess.run(  # noqa: S603
            [
                bash_bin,
                str(repo_root / "scripts" / "restore_metadata.sh"),
                str(dump_file),
                "--yes-restore",
            ],
            env={**os.environ, "DATABASE_URL": url_dst, "SCHEDULER_ENABLED": "true"},
            capture_output=True,
            text=True,
        )
        assert bad_sched.returncode != 0

        # Open active session on db_src -> restore_metadata.sh MUST refuse to overwrite active DB
        with psycopg.connect(url_src) as active_conn:
            assert active_conn.execute("SELECT 1").fetchone() == (1,)
            bad_active = subprocess.run(  # noqa: S603
                [
                    bash_bin,
                    str(repo_root / "scripts" / "restore_metadata.sh"),
                    str(dump_file),
                    "--yes-restore",
                ],
                env={**os.environ, "DATABASE_URL": url_src, "SCHEDULER_ENABLED": "false"},
                capture_output=True,
                text=True,
            )
            assert bad_active.returncode != 0
            assert "ACTIVE_DB_SESSIONS" in bad_active.stderr

        # 2. Clean restore into stopped db_dst -> restored running/pending halted safely
        subprocess.run(  # noqa: S603
            [
                bash_bin,
                str(repo_root / "scripts" / "restore_metadata.sh"),
                str(dump_file),
                "--yes-restore",
            ],
            env={**os.environ, "DATABASE_URL": url_dst, "SCHEDULER_ENABLED": "false"},
            check=True,
            capture_output=True,
            text=True,
        )

        # Even booting with auto_recovery=False and then with auto_recovery=True+scheduler=True
        # MUST NOT auto-execute restored running/pending records!
        for auto_rec, sched_on in ((False, False), (True, True)):
            app_verify = create_app(
                Settings(
                    database_url=url_dst,  # type: ignore[arg-type]
                    credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                    credential_active_key_id="v1",
                    scheduler_enabled=sched_on,
                    execution_auto_recovery_on_startup=auto_rec,
                )
            )
            with TestClient(app_verify) as client_v:
                login_live_test_client(client_v, app_verify)
                r1 = client_v.get(f"/api/v1/runs/{running_id}").json()
                r2 = client_v.get(f"/api/v1/runs/{pending_id}").json()
                assert r1["status"] == "intervention_required"
                assert r2["status"] == "intervention_required"
                assert r1["error"]["code"] == "RESTORE_INTERVENTION_REQUIRED"
                if auto_rec and sched_on:
                    import time as _t

                    _t.sleep(0.5)
                # Destination row 2 MUST remain unwritten without explicit operator authorization!
                with psycopg.connect(url_src) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM t12_rs.d").fetchone() == (1,)
                with psycopg.connect(url_dst) as conn:
                    assert conn.execute(
                        "SELECT checkpoint_state, write_outcome FROM sync_checkpoints "
                        "WHERE run_id = %s AND sequence_no = 2",
                        (running_id,),
                    ).fetchone() == ("ambiguous", "ambiguous")
                    assert conn.execute(
                        "SELECT job_status, reason_code FROM scheduled_execution_jobs "
                        "WHERE id = %s",
                        (job_id,),
                    ).fetchone() == ("cancelled", "RESTORE_SAFETY_CANCELLED")

        # Wrong keyring fails cleanly; correct keyring decrypts + explicit operator resume writes!
        import base64

        wrong_key = base64.b64encode(b"9" * 32).decode()
        app_wrong = create_app(
            Settings(
                database_url=url_dst,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{wrong_key}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
                execution_auto_recovery_on_startup=False,
            )
        )
        with TestClient(app_wrong) as client_w:
            login_live_test_client(client_w, app_wrong)
            bad_test = client_w.post(f"/api/v1/connections/{c_src['id']}/test")
            assert bad_test.status_code >= 400
            assert _TEST_MASTER_KEY_B64 not in bad_test.text

        app_op = create_app(
            Settings(
                database_url=url_dst,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
                execution_auto_recovery_on_startup=False,
            )
        )
        with TestClient(app_op) as client_op:
            login_live_test_client(client_op, app_op)
            assert client_op.post(f"/api/v1/connections/{c_src['id']}/test").json()["status"] == (
                "connected"
            )
            resumed = client_op.post(
                f"/api/v1/runs/{running_id}/recover",
                json={"action": "resume", "actor": "release-op", "waitForCompletion": True},
            )
            assert resumed.status_code == 202
            assert resumed.json()["status"] == "completed"
            with psycopg.connect(url_src) as conn:
                assert conn.execute("SELECT COUNT(*) FROM t12_rs.d").fetchone() == (2,)
    finally:
        dump_file.unlink(missing_ok=True)
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname IN (%s, %s) AND pid <> pg_backend_pid()",
                (db_src, db_dst),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_src))
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_dst))
            )


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_retention_protects_intervention_required() -> None:
    """Verify log retention protects intervention_required and active runs while staying bounded."""
    _apply_all_migrations(_TEST_DB_URL)
    pg_schema = f"t12_ret_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        conn.execute(
            sql.SQL(
                "CREATE SCHEMA {sch}; CREATE TABLE {sch}.t (id INT PRIMARY KEY, v TEXT);"
            ).format(sch=sql.Identifier(pg_schema))
        )

    app = create_app(
        Settings(
            database_url=_TEST_DB_URL,  # type: ignore[arg-type]
            credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
            credential_active_key_id="v1",
            scheduler_enabled=False,
        )
    )
    run_ids: list[str] = []
    try:
        with TestClient(app) as client:
            login_live_test_client(client, app)
            c1 = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Ret Src {pg_schema}"),
            ).json()
            c2 = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Ret Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{c1['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{c2['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            mp = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Ret Map {pg_schema}",
                    "sourceConnectionId": c1["id"],
                    "sourceObjectKey": f"{pg_schema}.t",
                    "destinationConnectionId": c2["id"],
                    "destinationObjectKey": f"{pg_schema}.t",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        }
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{mp['id']}/validate")
            pipe = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Ret Pipe {pg_schema}",
                    "sourceConnectionId": c1["id"],
                    "sourceObjectKey": f"{pg_schema}.t",
                    "destinationConnectionId": c2["id"],
                    "destinationObjectKey": f"{pg_schema}.t",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 10},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"]},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{pipe['id']}/validate")
            seed = client.post(
                f"/api/v1/pipelines/{pipe['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            run_done = seed["id"]
            run_interv = str(uuid.uuid4())
            run_active = str(uuid.uuid4())
            run_ids.extend([run_done, run_interv, run_active])

            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                snap = conn.execute(
                    "SELECT execution_snapshot FROM sync_runs WHERE id = %s",
                    (run_done,),
                ).fetchone()
                assert snap is not None
                snap_json = json.dumps(snap[0])
                conn.execute("DELETE FROM sync_execution_logs WHERE run_id = %s", (run_done,))
                conn.execute(
                    "DELETE FROM sync_execution_logs WHERE event_at < NOW() - INTERVAL '25 days'"
                )
                for rid, st in ((run_interv, "intervention_required"), (run_active, "running")):
                    conn.execute(
                        """
                        INSERT INTO sync_runs (
                            id, pipeline_id, pipeline_version, mapping_id, mapping_version,
                            trigger_type, sync_mode, write_strategy,
                            source_connection_id, source_object_key,
                            destination_connection_id, destination_object_key,
                            execution_snapshot, status, started_at
                        )
                        VALUES (
                            %s, %s, 1, %s, 1,
                            'manual', 'full', 'upsert',
                            %s, %s, %s, %s,
                            %s::jsonb, %s, NOW()
                        )
                        """,
                        (
                            rid,
                            pipe["id"],
                            mp["id"],
                            c1["id"],
                            f"{pg_schema}.t",
                            c2["id"],
                            f"{pg_schema}.t",
                            snap_json,
                            st,
                        ),
                    )
                for rid, count in ((run_done, 120), (run_interv, 3), (run_active, 2)):
                    for seq in range(1, count + 1):
                        conn.execute(
                            """
                            INSERT INTO sync_execution_logs (
                                id, run_id, pipeline_id, sequence_no, severity,
                                event_code, phase, message, context, event_at
                            )
                            VALUES (
                                %s, %s, %s, %s, 'ERROR',
                                'TEST_EVENT', 'write', 'Aged diagnostic', '{}'::jsonb,
                                NOW() - INTERVAL '45 days'
                            )
                            """,
                            (str(uuid.uuid4()), rid, pipe["id"], seq),
                        )

            dry = client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": True, "batchLimit": 100},
            ).json()
            assert dry["eligibleCount"] == 120
            assert dry["deletedCount"] == 0
            assert dry["activeRunsProtected"] >= 2

            batch1 = client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": False, "batchLimit": 100},
            ).json()
            assert batch1["deletedCount"] == 100
            assert batch1["activeRunsProtected"] >= 2

            batch2 = client.post(
                "/api/v1/monitoring/logs/retention",
                json={"retentionDays": 30, "dryRun": False, "batchLimit": 100},
            ).json()
            assert batch2["deletedCount"] == 20

            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    "SELECT COUNT(*) FROM sync_execution_logs WHERE run_id = %s",
                    (run_done,),
                ).fetchone() == (0,)
                assert conn.execute(
                    "SELECT COUNT(*) FROM sync_execution_logs WHERE run_id = %s",
                    (run_interv,),
                ).fetchone() == (3,)
                assert conn.execute(
                    "SELECT COUNT(*) FROM sync_execution_logs WHERE run_id = %s",
                    (run_active,),
                ).fetchone() == (2,)
    finally:
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            for rid in run_ids:
                conn.execute("DELETE FROM sync_execution_logs WHERE run_id = %s", (rid,))
                conn.execute("DELETE FROM sync_runs WHERE id = %s", (rid,))
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')
        _cleanup_residual_test_runs(_TEST_DB_URL)


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_postgresql_16_task12_write_inflight_renewal_and_singletx_rollback() -> None:
    """Verify lease renewal during slow writes, in-flight ambiguity fence, & single-TX rollback."""
    _apply_all_migrations(_TEST_DB_URL)
    pg_schema = f"t12_wr_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
        conn.execute(
            sql.SQL(
                """
                CREATE SCHEMA {sch};
                CREATE TABLE {sch}.src (id INT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE {sch}.dst (id INT PRIMARY KEY, v TEXT NOT NULL);
                INSERT INTO {sch}.src VALUES (1, 'a'), (2, 'b');
                """
            ).format(sch=sql.Identifier(pg_schema))
        )

    from contextlib import asynccontextmanager

    from app.services.execution.writers import (
        DestinationWriterRegistry,
        DestinationWriteSession,
        MongoDestinationWriter,
        MysqlDestinationWriter,
        PostgresDestinationWriter,
        WriterContext,
    )

    write_mode = {"mode": "slow_renew"}
    real_pg_writer = PostgresDestinationWriter()

    class _ControlledSession(DestinationWriteSession):
        def __init__(self, inner: DestinationWriteSession, run_id: str) -> None:
            self._inner = inner
            self._run_id = run_id
            self._batch = 0

        async def write_batch(self, rows: list[dict[str, Any]]) -> Any:
            self._batch += 1
            mode = write_mode["mode"]
            if mode == "slow_renew":
                await asyncio.sleep(2.3)
                return await self._inner.write_batch(rows)
            if mode == "expire_during_inflight" and self._batch == 1:
                with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                    conn.execute(
                        "UPDATE sync_runs SET recovery_lease_expires_at = NOW() - INTERVAL '10s' "
                        "WHERE id = %s",
                        (self._run_id,),
                    )
                return await self._inner.write_batch(rows)
            if mode == "expire_before_singletx_commit" and self._batch == 2:
                res = await self._inner.write_batch(rows)
                with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                    conn.execute(
                        "UPDATE sync_runs SET recovery_lease_expires_at = NOW() - INTERVAL '10s' "
                        "WHERE id = %s",
                        (self._run_id,),
                    )
                await asyncio.sleep(0.05)
                return res
            return await self._inner.write_batch(rows)

    class _ControlledPgWriter(PostgresDestinationWriter):
        @asynccontextmanager
        async def open_session(self, ctx: WriterContext) -> AsyncIterator[DestinationWriteSession]:
            async with real_pg_writer.open_session(ctx) as inner:
                yield _ControlledSession(inner, ctx.run_id)

    app = create_app(
        Settings(
            database_url=_TEST_DB_URL,  # type: ignore[arg-type]
            credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
            credential_active_key_id="v1",
            scheduler_enabled=False,
        ),
        writer_registry=DestinationWriterRegistry(
            writers={
                "PostgreSQL": _ControlledPgWriter(),
                "MySQL": MysqlDestinationWriter(),
                "MongoDB": MongoDestinationWriter(),
            }
        ),
    )
    app.state.sync_execution_service._active_lease_seconds = 2
    app.state.sync_execution_service._lease_renewal_interval_seconds = 0.35

    try:
        with TestClient(app) as client:
            assert client.portal is not None
            login_live_test_client(client, app)
            c1 = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Wr Src {pg_schema}"),
            ).json()
            c2 = client.post(
                "/api/v1/connections",
                json=_parse_pg_connection_payload(_TEST_DB_URL, f"Wr Dst {pg_schema}"),
            ).json()
            client.post(
                f"/api/v1/connections/{c1['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            client.post(
                f"/api/v1/connections/{c2['id']}/discover",
                json={"options": {"includeSchemas": [pg_schema]}},
            )
            mp = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"Wr Map {pg_schema}",
                    "sourceConnectionId": c1["id"],
                    "sourceObjectKey": f"{pg_schema}.src",
                    "destinationConnectionId": c2["id"],
                    "destinationObjectKey": f"{pg_schema}.dst",
                    "rules": [
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "id",
                            "destinationFieldPath": "id",
                            "ordinalPosition": 1,
                        },
                        {
                            "mappingType": "direct",
                            "sourceFieldPath": "v",
                            "destinationFieldPath": "v",
                            "ordinalPosition": 2,
                        },
                    ],
                },
            ).json()
            client.post(f"/api/v1/mappings/{mp['id']}/validate")
            pipe_batch = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Wr Batch {pg_schema}",
                    "sourceConnectionId": c1["id"],
                    "sourceObjectKey": f"{pg_schema}.src",
                    "destinationConnectionId": c2["id"],
                    "destinationObjectKey": f"{pg_schema}.dst",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{pipe_batch['id']}/validate")

            # A. Slow write > lease TTL succeeds via independent _lease_renewal_loop
            write_mode["mode"] = "slow_renew"
            r_slow = client.post(
                f"/api/v1/pipelines/{pipe_batch['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_slow["status"] == "completed"
            assert r_slow["counters"]["rowsInserted"] == 2

            # B. Lease expires during batch #1 write: stale worker stops before batch #2,
            # does not commit cp #1, and recovery flags ambiguous -> intervention_required!
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(f'TRUNCATE TABLE "{pg_schema}".dst')
            write_mode["mode"] = "expire_during_inflight"
            r_amb = client.post(
                f"/api/v1/pipelines/{pipe_batch['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_amb["status"] == "running"
            assert r_amb["counters"]["batchesCompleted"] == 0

            async def _recover_amb() -> int:
                return await app.state.sync_execution_service.recover_interrupted_runs()

            assert client.portal.call(_recover_amb) == 1
            r_amb_after = client.get(f"/api/v1/runs/{r_amb['id']}").json()
            assert r_amb_after["status"] == "intervention_required"
            assert r_amb_after["error"]["code"] == "AMBIGUOUS_WRITE_OUTCOME"

            # C. Single-transaction mode (commitPerBatch=False) rolls back if lease expired!
            pipe_tx = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Wr Tx {pg_schema}",
                    "sourceConnectionId": c1["id"],
                    "sourceObjectKey": f"{pg_schema}.src",
                    "destinationConnectionId": c2["id"],
                    "destinationObjectKey": f"{pg_schema}.dst",
                    "mappingId": mp["id"],
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 1},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": False},
                },
            ).json()
            client.post(f"/api/v1/pipelines/{pipe_tx['id']}/validate")
            with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
                conn.execute(f'TRUNCATE TABLE "{pg_schema}".dst')
            write_mode["mode"] = "expire_before_singletx_commit"
            r_tx = client.post(
                f"/api/v1/pipelines/{pipe_tx['id']}/runs",
                json={"waitForCompletion": True},
            ).json()
            assert r_tx["status"] == "running"
            with psycopg.connect(_TEST_DB_URL) as conn:
                assert conn.execute(
                    sql.SQL("SELECT COUNT(*) FROM {sch}.dst").format(sch=sql.Identifier(pg_schema))
                ).fetchone() == (0,)
    finally:
        _cleanup_residual_test_runs(_TEST_DB_URL)
        with psycopg.connect(_TEST_DB_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{pg_schema}" CASCADE')


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
@pytest.mark.parametrize("start_version", ["0009", "0010", "0011"])
def test_live_postgresql_16_task12_migration_upgrades_preserve_records(
    tmp_path: Path,
    start_version: str,
) -> None:
    """Verify clean upgrades from 0009, 0010, and 0011 to 0012 preserve existing records."""
    parsed = urlsplit(_TEST_DB_URL)
    admin_url = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    db_name = f"db_t12_upg_{start_version}_{uuid.uuid4().hex[:6]}"
    db_url = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_name}", parsed.query, ""))

    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_name)))

    try:
        from app.db.migrations import discover_migrations

        subset_dir = tmp_path / f"migrations_{start_version}"
        subset_dir.mkdir(parents=True, exist_ok=True)
        for mig in discover_migrations():
            if mig.version <= start_version:
                shutil.copy2(mig.path, subset_dir / mig.path.name)

        async def _run_partial() -> None:
            mgr = DatabaseManager(Settings(database_url=db_url))  # type: ignore[arg-type]
            await mgr.startup()
            try:
                await MigrationRunner(mgr, migrations_dir=subset_dir).apply_pending()
            finally:
                await mgr.shutdown()

        asyncio.run(_run_partial())

        # Insert realistic pre-existing connection + pipeline + run records prior to upgrade
        conn_id = str(uuid.uuid4())
        map_id = str(uuid.uuid4())
        pipe_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())
        enc = CredentialEncryptionService.from_settings(
            Settings(
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
            )
        )
        from app.schemas.connections import SqlStoredCredentials

        sealed = enc.encrypt(
            connection_id=conn_id,
            connector_type="PostgreSQL",
            credentials=SqlStoredCredentials(username="databridge", password="secret"),
        )
        cfg_json = json.dumps({"host": "127.0.0.1", "port": 5432, "database": "db"})
        with psycopg.connect(db_url, autocommit=True) as c:
            c.execute(
                """
                INSERT INTO connections (
                    id, name, connector_type, endpoint, config, auth_configured
                )
                VALUES (%s, 'PreUpgrade PG', 'PostgreSQL', '127.0.0.1:5432/db', %s::jsonb, TRUE)
                """,
                (conn_id, cfg_json),
            )
            c.execute(
                """
                INSERT INTO connection_credentials (
                    connection_id, ciphertext, nonce, key_id, algorithm, format_version
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    conn_id,
                    sealed.ciphertext,
                    sealed.nonce,
                    sealed.key_id,
                    sealed.algorithm,
                    sealed.format_version,
                ),
            )
            c.execute(
                """
                INSERT INTO mappings (
                    id, name, source_connection_id, source_object_key,
                    destination_connection_id, destination_object_key,
                    status, mapping_version
                )
                VALUES (%s, 'PreUpgrade Map', %s, 'public.s', %s, 'public.d', 'valid', 1)
                """,
                (map_id, conn_id, conn_id),
            )
            c.execute(
                """
                INSERT INTO pipelines (
                    id, name, source_connection_id, source_object_key,
                    destination_connection_id, destination_object_key,
                    mapping_id, sync_mode, write_strategy,
                    status, is_enabled, pipeline_version
                )
                VALUES (
                    %s, 'PreUpgrade Pipe', %s, 'public.s',
                    %s, 'public.d', %s, 'full', 'upsert', 'ready', TRUE, 1
                )
                """,
                (pipe_id, conn_id, conn_id, map_id),
            )
            c.execute(
                """
                INSERT INTO sync_runs (
                    id, pipeline_id, pipeline_version, mapping_id, mapping_version,
                    trigger_type, sync_mode, write_strategy,
                    source_connection_id, source_object_key,
                    destination_connection_id, destination_object_key,
                    execution_snapshot, status, rows_inserted
                )
                VALUES (
                    %s, %s, 1, %s, 1, 'manual', 'full', 'upsert',
                    %s, 'public.s', %s, 'public.d', '{}'::jsonb, 'completed', 42
                )
                """,
                (run_id, pipe_id, map_id, conn_id, conn_id),
            )

        # Upgrade cleanly to 0012 and verify repeated idempotent call applies 0 more
        async def _upgrade_and_repeat() -> tuple[list[str], int]:
            mgr = DatabaseManager(Settings(database_url=db_url))  # type: ignore[arg-type]
            await mgr.startup()
            try:
                runner = MigrationRunner(mgr)
                first = await runner.apply_pending()
                second = await runner.apply_pending()
                st = await runner.status()
                assert st.current_version == "0013"
                assert second == []
                return [m.version for m in first], len(st.applied)
            finally:
                await mgr.shutdown()

        applied_now, total_applied = asyncio.run(_upgrade_and_repeat())
        expected_tail = [f"{v:04d}" for v in range(int(start_version) + 1, 14)]
        assert applied_now == expected_tail
        assert total_applied == 13

        # Verify preserved records & credentials after upgrade + app boot
        app_upg = create_app(
            Settings(
                database_url=db_url,  # type: ignore[arg-type]
                credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
                credential_active_key_id="v1",
                scheduler_enabled=False,
            )
        )
        with TestClient(app_upg) as client:
            login_live_test_client(client, app_upg)
            assert client.get(f"/api/v1/connections/{conn_id}").json()["name"] == "PreUpgrade PG"
            assert client.get(f"/api/v1/pipelines/{pipe_id}").json()["name"] == "PreUpgrade Pipe"
            assert client.get(f"/api/v1/runs/{run_id}").json()["counters"]["rowsInserted"] == 42
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_name))
            )
