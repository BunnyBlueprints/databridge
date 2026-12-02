"""Structured, secret-safe execution event recorder and timeline/metrics derivation."""

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.errors import sanitize_error_message
from app.core.logging import redact_sensitive_text
from app.schemas.monitoring import (
    ExecutionLogPhase,
    ExecutionLogSeverity,
    RunPerformanceMetrics,
    RunProcessingMetrics,
    RunReliabilityMetricsSummary,
    RunTimingMetrics,
    SyncExecutionLogResponse,
    SyncRunMetricsResponse,
    TimelineEventEntry,
)
from app.schemas.sync_runs import SyncCheckpointResponse, SyncCheckpointStateCounts, SyncRunResponse

logger = logging.getLogger("databridge.api")

EVENT_RUN_CREATED = "RUN_CREATED"
EVENT_SCHEDULE_TRIGGERED = "SCHEDULE_TRIGGERED"
EVENT_RUN_STARTED = "RUN_STARTED"
EVENT_EXTRACTION_COMPLETED = "EXTRACTION_BATCH_READ"
EVENT_TRANSFORMATION_COMPLETED = "TRANSFORMATION_BATCH_APPLIED"
EVENT_BATCH_WRITTEN = "DESTINATION_BATCH_WRITTEN"
EVENT_CHECKPOINT_COMMITTED = "CHECKPOINT_COMMITTED"
EVENT_SINGLE_TX_COMMITTED = "SINGLE_TX_COMMITTED"
EVENT_RETRY_SCHEDULED = "RETRY_SCHEDULED"
EVENT_RETRY_RESUMED = "RETRY_ATTEMPT_STARTED"
EVENT_RECOVERY_CLAIMED = "RECOVERY_CLAIMED"
EVENT_RECOVERY_RESUMED = "RECOVERY_RESUMED"
EVENT_RECOVERY_BLOCKED = "RECOVERY_BLOCKED"
EVENT_INTERVENTION_REQUIRED = "INTERVENTION_REQUIRED"
EVENT_INTERVENTION_ABORTED = "INTERVENTION_ABORTED"
EVENT_CURSOR_COMMITTED = "CURSOR_COMMITTED"
EVENT_CANCEL_REQUESTED = "CANCEL_REQUESTED"
EVENT_RUN_CANCELLED = "RUN_CANCELLED"
EVENT_RUN_COMPLETED = "RUN_COMPLETED"
EVENT_RUN_FAILED = "RUN_FAILED"

_FORBIDDEN_CONTEXT_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "apikey",
        "api_key",
        "bearertoken",
        "authorization",
        "credentials",
        "encryptedcredentials",
        "rawrow",
        "rawrows",
        "rows",
        "records",
        "sampledata",
        "connectionuri",
        "dsn",
        "conninfo",
    }
)


def sanitize_log_message(
    raw_message: str | None,
    fallback: str,
    *,
    known_secrets: tuple[str, ...] = (),
    known_usernames: tuple[str, ...] = (),
    max_chars: int = 500,
) -> str:
    """Sanitize a log message against tracebacks, newlines, credentials, and size overflow."""
    cleaned = sanitize_error_message(
        raw_message,
        fallback,
        known_secrets=known_secrets,
        known_usernames=known_usernames,
    )
    single_line = cleaned.replace("\r", " ").replace("\n", " ").strip()
    if not single_line:
        return fallback[:max_chars]
    if len(single_line) > max_chars:
        return f"{single_line[: max_chars - 1]}…"
    return single_line


def _sanitize_context_value(
    value: Any,
    *,
    known_secrets: tuple[str, ...],
    known_usernames: tuple[str, ...],
    depth: int = 0,
) -> Any:
    if depth >= 3:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, datetime):
        return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, str):
        return sanitize_log_message(
            value,
            "[redacted]",
            known_secrets=known_secrets,
            known_usernames=known_usernames,
            max_chars=240,
        )
    if isinstance(value, list):
        if len(value) > 10:
            items = [
                _sanitize_context_value(
                    item,
                    known_secrets=known_secrets,
                    known_usernames=known_usernames,
                    depth=depth + 1,
                )
                for item in value[:10]
            ]
            items.append(f"...+{len(value) - 10} more")
            return items
        return [
            _sanitize_context_value(
                item,
                known_secrets=known_secrets,
                known_usernames=known_usernames,
                depth=depth + 1,
            )
            for item in value
        ]
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in list(value.items())[:25]:
            key_str = str(k)[:64]
            if key_str.lower() in _FORBIDDEN_CONTEXT_KEYS:
                sanitized[key_str] = "[REDACTED]"
                continue
            sanitized[key_str] = _sanitize_context_value(
                v,
                known_secrets=known_secrets,
                known_usernames=known_usernames,
                depth=depth + 1,
            )
        return sanitized
    return redact_sensitive_text(str(value))[:200]


def sanitize_log_context(
    context: dict[str, Any] | None,
    *,
    known_secrets: tuple[str, ...] = (),
    known_usernames: tuple[str, ...] = (),
    max_bytes: int = 4096,
) -> dict[str, Any]:
    """Sanitize structured log context and strictly bound its UTF-8 JSON size."""
    if not context:
        return {}
    cleaned = _sanitize_context_value(
        context,
        known_secrets=known_secrets,
        known_usernames=known_usernames,
        depth=0,
    )
    if not isinstance(cleaned, dict):
        return {}

    encoded = json.dumps(cleaned, separators=(",", ":"), sort_keys=True, default=str).encode(
        "utf-8"
    )
    if len(encoded) <= max_bytes:
        return cleaned

    trimmed: dict[str, Any] = {}
    for key in cleaned:
        candidate = {**trimmed, key: cleaned[key]}
        if (
            len(
                json.dumps(
                    {**candidate, "truncated": True}, separators=(",", ":"), sort_keys=True
                ).encode("utf-8")
            )
            <= max_bytes
        ):
            trimmed = candidate
        else:
            trimmed["truncated"] = True
            break
    return trimmed


@dataclass
class ExecutionEventRecorder:
    """Buffered, failure-isolated structured execution log collector for a single run."""

    log_repo: Any | None
    run_id: str
    pipeline_id: str
    starting_sequence: int = 0
    max_context_bytes: int = 4096
    max_message_chars: int = 500
    flush_batch_size: int = 20
    known_secrets: tuple[str, ...] = ()
    known_usernames: tuple[str, ...] = ()
    _seq: int = field(init=False, default=0)
    _buffer: list[dict[str, Any]] = field(init=False, default_factory=list)
    _lock: asyncio.Lock = field(init=False, default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        self._seq = max(0, self.starting_sequence)

    def update_secrets(self, secrets: tuple[str, ...], usernames: tuple[str, ...]) -> None:
        """Bind decrypted credential tokens for defense-in-depth redaction."""
        self.known_secrets = secrets
        self.known_usernames = usernames

    async def init_sequence_from_db(self) -> None:
        """Sync sequence counter above existing persisted logs when resuming a run."""
        if self.log_repo is None:
            return
        try:
            max_seq = await self.log_repo.get_max_sequence(self.run_id)
            if max_seq > self._seq:
                self._seq = max_seq
        except Exception as exc:
            logger.debug("Unable to read max log sequence for run_id=%s: %s", self.run_id, exc)

    async def record(
        self,
        *,
        severity: ExecutionLogSeverity,
        event_code: str,
        message: str,
        phase: ExecutionLogPhase | None = None,
        context: dict[str, Any] | None = None,
        flush_now: bool = False,
    ) -> None:
        """Queue a sanitized execution event and optionally flush to PostgreSQL safely."""
        async with self._lock:
            self._seq += 1
            entry = {
                "id": str(uuid.uuid4()),
                "run_id": self.run_id,
                "pipeline_id": self.pipeline_id,
                "sequence_no": self._seq,
                "severity": severity,
                "event_code": event_code[:64],
                "phase": phase,
                "message": sanitize_log_message(
                    message,
                    event_code,
                    known_secrets=self.known_secrets,
                    known_usernames=self.known_usernames,
                    max_chars=self.max_message_chars,
                ),
                "context": sanitize_log_context(
                    context,
                    known_secrets=self.known_secrets,
                    known_usernames=self.known_usernames,
                    max_bytes=self.max_context_bytes,
                ),
                "event_at": datetime.now(UTC),
            }
            self._buffer.append(entry)
            should_flush = flush_now or len(self._buffer) >= self.flush_batch_size

        if should_flush:
            await self.flush()

    async def flush(self) -> None:
        """Flush buffered logs to PostgreSQL without propagating failures into sync flow."""
        if self.log_repo is None:
            return
        async with self._lock:
            if not self._buffer:
                return
            batch = list(self._buffer)
            self._buffer.clear()

        try:
            await self.log_repo.append_logs(batch)
        except Exception as exc:
            logger.warning(
                "Non-fatal failure persisting %d execution log entries for run_id=%s: %s",
                len(batch),
                self.run_id,
                type(exc).__name__,
            )


def compute_run_metrics(
    *,
    run: SyncRunResponse,
    checkpoint_counts: SyncCheckpointStateCounts,
    replay_safe: bool,
    checkpoints: list[SyncCheckpointResponse] | None = None,
) -> SyncRunMetricsResponse:
    """Compute honest, division-safe execution and performance metrics for a single run."""
    queue_wait_ms: int | None = None
    if run.startedAt is not None:
        queue_wait_ms = max(0, int((run.startedAt - run.createdAt).total_seconds() * 1000))

    total_duration_ms = run.durationMs
    if total_duration_ms is None and run.startedAt is not None:
        if run.finishedAt is not None:
            total_duration_ms = max(0, int((run.finishedAt - run.startedAt).total_seconds() * 1000))
        elif run.status in ("pending", "running", "retrying", "recovering"):
            total_duration_ms = max(
                0, int((datetime.now(UTC) - run.startedAt).total_seconds() * 1000)
            )

    replayed_batches = run.replayedBatches
    if replayed_batches == 0 and checkpoints:
        replayed_batches = sum(1 for cp in checkpoints if cp.retryCount > 0)

    total_checkpoints = (
        checkpoint_counts.pending
        + checkpoint_counts.processing
        + checkpoint_counts.committed
        + checkpoint_counts.failed
        + checkpoint_counts.retryPending
        + checkpoint_counts.ambiguous
    )
    attempted_batches = run.attemptedBatches
    if attempted_batches == 0:
        attempted_batches = max(
            run.counters.batchesCompleted,
            total_checkpoints + replayed_batches,
        )

    timing = RunTimingMetrics(
        queueWaitMs=queue_wait_ms,
        totalDurationMs=total_duration_ms,
        extractDurationMs=run.extractDurationMs,
        transformDurationMs=run.transformDurationMs,
        writeDurationMs=run.writeDurationMs,
        retryBackoffDurationMs=run.retryBackoffDurationMs,
        recoveryDurationMs=run.recoveryDurationMs,
    )

    rows_committed = run.counters.rowsInserted + run.counters.rowsUpdated + run.counters.rowsSkipped
    processing = RunProcessingMetrics(
        rowsExtracted=run.counters.rowsExtracted,
        rowsTransformed=run.counters.rowsTransformed,
        rowsInserted=run.counters.rowsInserted,
        rowsUpdated=run.counters.rowsUpdated,
        rowsSkipped=run.counters.rowsSkipped,
        rowsFailed=run.counters.rowsFailed,
        rowsCommitted=rows_committed,
        batchesCompleted=run.counters.batchesCompleted,
        attemptedBatches=attempted_batches,
        retriedBatches=run.retriedBatches,
        replayedBatches=replayed_batches,
    )

    rows_per_sec: float | None = None
    batches_per_sec: float | None = None
    avg_batch_ms: float | None = None
    if total_duration_ms is not None and total_duration_ms > 0:
        elapsed_sec = total_duration_ms / 1000.0
        if run.counters.rowsExtracted > 0 or run.status in ("completed", "failed", "cancelled"):
            rows_per_sec = round(run.counters.rowsExtracted / elapsed_sec, 2)
        if run.counters.batchesCompleted > 0 or run.status == "completed":
            batches_per_sec = round(run.counters.batchesCompleted / elapsed_sec, 3)

    if (
        total_duration_ms is not None
        and run.counters.batchesCompleted > 0
        and (
            run.status in ("completed", "failed", "cancelled", "intervention_required")
            or total_duration_ms > 0
        )
    ):
        avg_batch_ms = round(total_duration_ms / run.counters.batchesCompleted, 2)

    performance = RunPerformanceMetrics(
        rowsPerSecond=rows_per_sec,
        batchesPerSecond=batches_per_sec,
        avgBatchDurationMs=avg_batch_ms,
    )

    reliability = RunReliabilityMetricsSummary(
        retryAttempt=run.retryAttempt,
        maxRetries=run.maxRetries,
        recoveryCount=run.recoveryCount,
        idempotencyMode=run.idempotencyMode,
        replaySafe=replay_safe,
        requiresIntervention=run.status == "intervention_required",
        checkpointCounts=checkpoint_counts,
    )

    return SyncRunMetricsResponse(
        runId=run.id,
        pipelineId=run.pipelineId,
        status=run.status,
        syncMode=run.syncMode,
        startedAt=run.startedAt,
        finishedAt=run.finishedAt,
        timing=timing,
        processing=processing,
        performance=performance,
        reliability=reliability,
    )


def build_execution_timeline(
    *,
    run: SyncRunResponse,
    logs: list[SyncExecutionLogResponse],
    checkpoints: list[SyncCheckpointResponse],
) -> list[TimelineEventEntry]:
    """Assemble chronological execution timeline strictly from persisted logs and timestamps."""
    events: list[TimelineEventEntry] = []

    if logs:
        for entry in logs:
            events.append(
                TimelineEventEntry(
                    id=f"log-{entry.id}",
                    sequenceNo=entry.sequenceNo,
                    timestamp=entry.eventAt,
                    source="execution_log",
                    severity=entry.severity,
                    eventCode=entry.eventCode,
                    phase=entry.phase,
                    title=entry.eventCode.replace("_", " ").title(),
                    detail=entry.message,
                    context=entry.context,
                )
            )
    else:
        # Fallback for historical runs before Task 10 logs: emit only persisted timestamps!
        seq = 1
        events.append(
            TimelineEventEntry(
                id=f"run-created-{run.id}",
                sequenceNo=seq,
                timestamp=run.createdAt,
                source="run_lifecycle",
                severity="INFO",
                eventCode=EVENT_RUN_CREATED,
                phase="lifecycle",
                title="Run Created",
                detail=f"Manual {run.syncMode} sync run queued for v{run.pipelineVersion}.",
                context={"syncMode": run.syncMode, "writeStrategy": run.writeStrategy},
            )
        )
        if run.startedAt is not None:
            seq += 1
            events.append(
                TimelineEventEntry(
                    id=f"run-started-{run.id}",
                    sequenceNo=seq,
                    timestamp=run.startedAt,
                    source="run_lifecycle",
                    severity="INFO",
                    eventCode=EVENT_RUN_STARTED,
                    phase="lifecycle",
                    title="Execution Started",
                    detail=(
                        f"Execution started ({run.sourceObjectKey} -> {run.destinationObjectKey})."
                    ),
                    context={},
                )
            )
        for cp in checkpoints:
            ts = cp.committedAt or cp.updatedAt
            seq += 1
            events.append(
                TimelineEventEntry(
                    id=f"cp-{cp.id}",
                    sequenceNo=seq,
                    timestamp=ts,
                    source="checkpoint",
                    severity="ERROR"
                    if cp.checkpointState == "failed"
                    else ("WARNING" if cp.checkpointState == "ambiguous" else "INFO"),
                    eventCode=f"CHECKPOINT_{cp.checkpointState.upper()}",
                    phase="checkpoint",
                    title=f"Batch #{cp.sequenceNo} {cp.checkpointState.replace('_', ' ').title()}",
                    detail=(
                        f"Extracted {cp.rowsExtracted}, inserted {cp.rowsInserted}, "
                        f"updated {cp.rowsUpdated}, skipped {cp.rowsSkipped}."
                    ),
                    context={
                        "sequenceNo": cp.sequenceNo,
                        "writeOutcome": cp.writeOutcome,
                    },
                )
            )
        if run.lastResumedAt is not None:
            seq += 1
            events.append(
                TimelineEventEntry(
                    id=f"run-resumed-{run.id}",
                    sequenceNo=seq,
                    timestamp=run.lastResumedAt,
                    source="run_lifecycle",
                    severity="INFO",
                    eventCode=EVENT_RECOVERY_RESUMED,
                    phase="recovery",
                    title="Recovery Resumed",
                    detail=(
                        f"Recovery #{run.recoveryCount} resumed from checkpoint "
                        f"#{run.resumedFromCheckpointSeq or 0}."
                    ),
                    context={"recoveryCount": run.recoveryCount},
                )
            )
        if run.finishedAt is not None:
            seq += 1
            sev: ExecutionLogSeverity = (
                "ERROR"
                if run.status == "failed"
                else ("WARNING" if run.status in ("cancelled", "intervention_required") else "INFO")
            )
            events.append(
                TimelineEventEntry(
                    id=f"run-finished-{run.id}",
                    sequenceNo=seq,
                    timestamp=run.finishedAt,
                    source="run_lifecycle",
                    severity=sev,
                    eventCode=f"RUN_{run.status.upper()}",
                    phase="lifecycle",
                    title=f"Run {run.status.replace('_', ' ').title()}",
                    detail=(
                        run.error.message
                        if run.error is not None
                        else f"Final status: {run.status}."
                    ),
                    context={"durationMs": run.durationMs},
                )
            )

    events.sort(key=lambda item: (item.timestamp, item.sequenceNo))
    return events
