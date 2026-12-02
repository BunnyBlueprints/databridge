"""Unit tests for Task 10 execution observability, sanitization, metrics, and timelines."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.repositories.base import escape_like_pattern
from app.schemas.monitoring import SyncExecutionLogResponse
from app.schemas.sync_runs import (
    SyncCheckpointResponse,
    SyncCheckpointStateCounts,
    SyncRunCounters,
    SyncRunErrorInfo,
    SyncRunResponse,
)
from app.services.execution.observability import (
    EVENT_RUN_CREATED,
    EVENT_RUN_STARTED,
    ExecutionEventRecorder,
    build_execution_timeline,
    compute_run_metrics,
    sanitize_log_context,
    sanitize_log_message,
)


def _sample_run(
    *,
    status: str = "completed",
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    duration_ms: int | None = 1500,
    rows_extracted: int = 100,
    rows_inserted: int = 80,
    rows_updated: int = 15,
    rows_skipped: int = 5,
    rows_failed: int = 0,
    batches_completed: int = 2,
    extract_ms: int | None = 300,
    transform_ms: int | None = 120,
    write_ms: int | None = 900,
    retry_backoff_ms: int | None = None,
    recovery_ms: int | None = None,
    attempted_batches: int = 2,
    retried_batches: int = 0,
    replayed_batches: int = 0,
) -> SyncRunResponse:
    now = datetime.now(UTC)
    created = now - timedelta(seconds=10)
    return SyncRunResponse(
        id=uuid.uuid4(),
        pipelineId=uuid.uuid4(),
        pipelineName="Test Pipeline",
        pipelineVersion=1,
        mappingId=uuid.uuid4(),
        mappingVersion=1,
        triggerType="manual",
        status=status,  # type: ignore[arg-type]
        syncMode="full",
        writeStrategy="upsert",
        sourceConnectionId=uuid.uuid4(),
        sourceConnectorType="PostgreSQL",
        sourceObjectKey="public.users",
        destinationConnectionId=uuid.uuid4(),
        destinationConnectorType="PostgreSQL",
        destinationObjectKey="public.users_dst",
        executionSnapshot={},
        counters=SyncRunCounters(
            rowsExtracted=rows_extracted,
            rowsTransformed=rows_extracted,
            rowsInserted=rows_inserted,
            rowsUpdated=rows_updated,
            rowsSkipped=rows_skipped,
            rowsFailed=rows_failed,
            batchesCompleted=batches_completed,
        ),
        durationMs=duration_ms,
        extractDurationMs=extract_ms,
        transformDurationMs=transform_ms,
        writeDurationMs=write_ms,
        retryBackoffDurationMs=retry_backoff_ms,
        recoveryDurationMs=recovery_ms,
        attemptedBatches=attempted_batches,
        retriedBatches=retried_batches,
        replayedBatches=replayed_batches,
        startedAt=started_at,
        finishedAt=finished_at,
        createdAt=created,
        updatedAt=now,
    )


class _FakeLogRepo:
    def __init__(self, *, max_seq: int = 0, fail_append: bool = False) -> None:
        self.max_seq = max_seq
        self.fail_append = fail_append
        self.appended_batches: list[list[dict[str, Any]]] = []

    async def get_max_sequence(self, run_id: str) -> int:
        del run_id
        return self.max_seq

    async def append_logs(self, entries: list[dict[str, Any]]) -> int:
        if self.fail_append:
            raise RuntimeError("postgresql://secret_user:SecretPass99!@localhost:5432/db down")
        self.appended_batches.append(entries)
        return len(entries)


def test_log_message_and_context_sanitization() -> None:
    msg = sanitize_log_message(
        'Line1\nTraceback (most recent call last): File "/secret"\npostgresql://etl:Pass123!@db/prod',
        "fallback",
        known_secrets=("Pass123!", "TopSecretVal"),
        known_usernames=("etl",),
        max_chars=120,
    )
    assert "\n" not in msg
    assert "Pass123!" not in msg
    assert "postgresql://etl" not in msg
    assert len(msg) <= 120

    ctx = sanitize_log_context(
        {
            "batchSeq": 2,
            "password": "MyPassword123",
            "API_KEY": "ak_live_999",
            "rawRows": [{"id": 1, "ssn": "123-45"}],
            "nested": {"a": {"b": {"c": "too-deep"}}},
            "largeList": list(range(25)),
            "note": "connecting with TopSecretVal",
        },
        known_secrets=("TopSecretVal",),
        max_bytes=512,
    )
    assert ctx["batchSeq"] == 2
    assert ctx["password"] == "[REDACTED]"
    assert ctx["API_KEY"] == "[REDACTED]"
    assert ctx["rawRows"] == "[REDACTED]"
    assert "TopSecretVal" not in json.dumps(ctx)
    assert len(json.dumps(ctx, separators=(",", ":")).encode("utf-8")) <= 512

    huge_ctx = sanitize_log_context(
        {f"field_{i}": "x" * 180 for i in range(40)},
        max_bytes=600,
    )
    assert huge_ctx.get("truncated") is True
    assert len(json.dumps(huge_ctx, separators=(",", ":")).encode("utf-8")) <= 600


def test_execution_event_recorder_batching_sequence_and_isolation() -> None:
    async def _run() -> None:
        repo = _FakeLogRepo(max_seq=5)
        recorder = ExecutionEventRecorder(
            log_repo=repo,
            run_id=str(uuid.uuid4()),
            pipeline_id=str(uuid.uuid4()),
            flush_batch_size=3,
        )
        await recorder.init_sequence_from_db()
        recorder.update_secrets(("SuperSecretToken99",), ("privuser",))

        await recorder.record(
            severity="INFO",
            event_code=EVENT_RUN_STARTED,
            phase="lifecycle",
            message="Started with SuperSecretToken99",
            context={"apiKey": "123", "batch": 1},
        )
        assert len(repo.appended_batches) == 0

        await recorder.record(
            severity="INFO",
            event_code="STEP_2",
            phase="extract",
            message="Step 2",
        )
        await recorder.record(
            severity="INFO",
            event_code="STEP_3",
            phase="write",
            message="Step 3",
        )
        assert len(repo.appended_batches) == 1
        batch = repo.appended_batches[0]
        assert [e["sequence_no"] for e in batch] == [6, 7, 8]
        assert "SuperSecretToken99" not in batch[0]["message"]
        assert batch[0]["context"] == {"apiKey": "[REDACTED]", "batch": 1}

        # DB failure during log flush must never raise into execution engine
        failing_repo = _FakeLogRepo(fail_append=True)
        isolated = ExecutionEventRecorder(
            log_repo=failing_repo,
            run_id=str(uuid.uuid4()),
            pipeline_id=str(uuid.uuid4()),
            flush_batch_size=1,
        )
        await isolated.record(
            severity="ERROR",
            event_code="FAILED_LOG",
            message="Write error",
            flush_now=True,
        )

    asyncio.run(_run())


def test_compute_run_metrics_distinguishes_null_zero_and_division_safety() -> None:
    pending_run = _sample_run(
        status="pending",
        started_at=None,
        finished_at=None,
        duration_ms=None,
        rows_extracted=0,
        rows_inserted=0,
        rows_updated=0,
        rows_skipped=0,
        batches_completed=0,
        extract_ms=None,
        transform_ms=None,
        write_ms=None,
        attempted_batches=0,
    )
    m_pending = compute_run_metrics(
        run=pending_run,
        checkpoint_counts=SyncCheckpointStateCounts(),
        replay_safe=True,
    )
    assert m_pending.timing.queueWaitMs is None
    assert m_pending.timing.totalDurationMs is None
    assert m_pending.timing.extractDurationMs is None
    assert m_pending.performance.rowsPerSecond is None
    assert m_pending.performance.batchesPerSecond is None
    assert m_pending.performance.avgBatchDurationMs is None

    zero_dur_run = _sample_run(
        status="completed",
        started_at=datetime.now(UTC) - timedelta(seconds=2),
        finished_at=datetime.now(UTC),
        duration_ms=0,
        rows_extracted=0,
        rows_inserted=0,
        rows_updated=0,
        rows_skipped=0,
        batches_completed=0,
        attempted_batches=0,
    )
    m_zero = compute_run_metrics(
        run=zero_dur_run,
        checkpoint_counts=SyncCheckpointStateCounts(),
        replay_safe=False,
    )
    assert m_zero.timing.totalDurationMs == 0
    assert m_zero.performance.rowsPerSecond is None
    assert m_zero.performance.avgBatchDurationMs is None
    assert m_zero.processing.rowsCommitted == 0

    completed = _sample_run(
        status="completed",
        started_at=datetime.now(UTC) - timedelta(seconds=5),
        finished_at=datetime.now(UTC),
        duration_ms=2000,
        rows_extracted=200,
        rows_inserted=150,
        rows_updated=30,
        rows_skipped=20,
        batches_completed=4,
        attempted_batches=5,
        retried_batches=1,
        replayed_batches=0,
    )
    cp_replayed = SyncCheckpointResponse(
        id=uuid.uuid4(),
        runId=completed.id,
        pipelineId=completed.pipelineId,
        sequenceNo=1,
        checkpointState="committed",
        sourceBoundary={"boundaryKind": "offset"},
        snapshotFingerprint="a" * 64,
        rowsExtracted=50,
        rowsTransformed=50,
        rowsInserted=50,
        writeOutcome="committed",
        idempotencyKey="key-1",
        idempotencyStrategy="pg_upsert",
        retryCount=2,
        committedAt=datetime.now(UTC),
        createdAt=datetime.now(UTC),
        updatedAt=datetime.now(UTC),
    )
    m_comp = compute_run_metrics(
        run=completed,
        checkpoint_counts=SyncCheckpointStateCounts(committed=4),
        replay_safe=True,
        checkpoints=[cp_replayed],
    )
    assert m_comp.processing.rowsCommitted == 200
    assert m_comp.processing.replayedBatches == 1
    assert m_comp.performance.rowsPerSecond == 100.0
    assert m_comp.performance.batchesPerSecond == 2.0
    assert m_comp.performance.avgBatchDurationMs == 500.0


def test_build_execution_timeline_from_logs_and_legacy_fallback() -> None:
    t0 = datetime.now(UTC) - timedelta(seconds=30)
    run = _sample_run(
        status="failed",
        started_at=t0 + timedelta(seconds=2),
        finished_at=t0 + timedelta(seconds=10),
        duration_ms=8000,
    )
    run = run.model_copy(
        update={
            "createdAt": t0,
            "error": SyncRunErrorInfo(code="WRITE_ERR", message="Constraint error", phase="write"),
        }
    )
    log_entries = [
        SyncExecutionLogResponse(
            id=uuid.uuid4(),
            runId=run.id,
            pipelineId=run.pipelineId,
            sequenceNo=2,
            severity="ERROR",
            eventCode="RUN_FAILED",
            phase="write",
            message="Constraint error",
            context={},
            eventAt=t0 + timedelta(seconds=10),
            createdAt=t0 + timedelta(seconds=10),
        ),
        SyncExecutionLogResponse(
            id=uuid.uuid4(),
            runId=run.id,
            pipelineId=run.pipelineId,
            sequenceNo=1,
            severity="INFO",
            eventCode=EVENT_RUN_CREATED,
            phase="lifecycle",
            message="Created",
            context={},
            eventAt=t0,
            createdAt=t0,
        ),
    ]
    timeline = build_execution_timeline(run=run, logs=log_entries, checkpoints=[])
    assert [e.eventCode for e in timeline] == [EVENT_RUN_CREATED, "RUN_FAILED"]
    assert all(e.source == "execution_log" for e in timeline)

    fallback = build_execution_timeline(run=run, logs=[], checkpoints=[])
    assert [e.eventCode for e in fallback] == [EVENT_RUN_CREATED, EVENT_RUN_STARTED, "RUN_FAILED"]
    assert fallback[-1].detail == "Constraint error"


def test_escape_like_pattern() -> None:
    assert escape_like_pattern(r"foo%bar_baz\qux") == r"foo\%bar\_baz\\qux"
