"""Reliability primitives: idempotency, failure classification, backoff, and recovery."""

import asyncio
import hashlib
import json
import random
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from app.schemas.connection_test import ConnectorType
from app.schemas.pipelines import (
    InsertConflictBehavior,
    PipelineResponse,
    PipelineWriteStrategy,
)
from app.schemas.schemas import CanonicalFieldType, SchemaFieldResponse
from app.schemas.sync_runs import (
    SyncCheckpointResponse,
    SyncCheckpointStateCounts,
    SyncRunCounters,
    SyncRunErrorPhase,
    SyncRunResponse,
)
from app.services.execution.cursor import (
    CursorScalarValue,
    compare_cursor_values,
    parse_cursor_scalar,
    read_row_cursor_value,
    serialize_cursor_scalar,
)
from app.services.execution.errors import SyncExecutionError

FailureCategory = Literal["retryable", "non_retryable", "ambiguous", "cancelled"]

_RETRYABLE_PREWRITE_CODES = frozenset(
    {
        "CONNECTION_FAILED",
        "TRANSIENT_CONNECTION_ERROR",
        "TIMEOUT",
        "RATE_LIMITED",
        "TEMPORARY_UNAVAILABLE",
        "SERIALIZATION_FAILURE",
        "DEADLOCK_DETECTED",
    }
)

_CONFIRMED_ROLLBACK_WRITE_CODES = frozenset(
    {
        "SERIALIZATION_FAILURE",
        "DEADLOCK_DETECTED",
    }
)

_AMBIGUOUS_WRITE_CODES = frozenset(
    {
        "CONNECTION_FAILED",
        "TRANSIENT_CONNECTION_ERROR",
        "TIMEOUT",
        "TEMPORARY_UNAVAILABLE",
        "AMBIGUOUS_WRITE_OUTCOME",
    }
)

_NON_RETRYABLE_CODES = frozenset(
    {
        "INVALID_CONFIGURATION",
        "PIPELINE_VALIDATION_FAILED",
        "CONNECTOR_EXECUTION_UNSUPPORTED",
        "INCREMENTAL_EXECUTION_UNSUPPORTED",
        "CURSOR_CONFIGURATION_MISMATCH",
        "UNSUPPORTED_TRANSFORM",
        "DESTINATION_FIELD_NOT_FOUND",
        "SOURCE_FIELD_NOT_FOUND",
        "DUPLICATE_DESTINATION_FIELD",
        "MISSING_REQUIRED_FIELD",
        "INVALID_MAPPING_RULE",
        "ROW_TRANSFORM_FAILED",
        "NULL_VIOLATION",
        "DESTINATION_CONFLICT",
        "INVALID_IDENTIFIER",
        "INVALID_OBJECT_IDENTIFIER",
        "AUTHENTICATION_FAILED",
        "AUTHORIZATION_FAILED",
        "PERMISSION_DENIED",
        "NULL_CURSOR_VALUE",
        "INVALID_CURSOR_VALUE",
        "CURSOR_REGRESSION_DETECTED",
        "STALE_CURSOR_ADVANCEMENT",
        "CREDENTIAL_DECRYPTION_FAILED",
    }
)


@dataclass(frozen=True)
class IdempotencyAssessment:
    """Honest connector & write-strategy idempotency classification."""

    strategy: str
    replay_safe: bool
    supports_transactional_rollback: bool
    notes: str


@dataclass(frozen=True)
class FailureClassification:
    """Normalized reliability decision for an execution failure."""

    category: FailureCategory
    error_code: str
    message: str
    phase: SyncRunErrorPhase
    is_ambiguous: bool = False


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff retry policy."""

    max_retries: int = 0
    base_delay_seconds: float = 0.25
    multiplier: float = 2.0
    max_delay_seconds: float = 10.0
    jitter_ratio: float = 0.2


@dataclass(frozen=True)
class RecoveryAssessment:
    """Backend-authoritative recovery analysis of an interrupted or failed sync run."""

    can_resume: bool
    can_abort: bool
    requires_intervention: bool
    replay_safe: bool
    blocking_reason: str | None
    idempotency_mode: str
    reconstructed_counters: SyncRunCounters
    last_committed_sequence: int
    resume_from_sequence: int
    next_sequence_no: int
    resume_boundary: dict[str, Any] | None
    committed_max_cursor: CursorScalarValue | None
    ambiguous_checkpoints: list[SyncCheckpointResponse]


def determine_idempotency_strategy(
    *,
    connector_type: ConnectorType,
    write_strategy: PipelineWriteStrategy,
    conflict_key_fields: list[str],
    conflict_behavior: InsertConflictBehavior,
    destination_fields: list[SchemaFieldResponse] | None = None,
    mapped_dest_columns: list[str] | None = None,
) -> IdempotencyAssessment:
    """Evaluate actual idempotency and rollback safety for a destination configuration."""
    tx_rollback = connector_type == "PostgreSQL"
    if connector_type not in ("PostgreSQL", "MongoDB"):
        return IdempotencyAssessment(
            strategy="unsupported_connector",
            replay_safe=False,
            supports_transactional_rollback=False,
            notes=f"Connector '{connector_type}' is not verified for reliable replay.",
        )

    prefix = "pg" if connector_type == "PostgreSQL" else "mongo"
    if write_strategy == "upsert":
        if conflict_key_fields:
            return IdempotencyAssessment(
                strategy=f"{prefix}_upsert_conflict_key",
                replay_safe=True,
                supports_transactional_rollback=tx_rollback,
                notes=(
                    "Upsert replay overwrites deterministic conflict keys without creating "
                    "duplicate destination records."
                ),
            )
        return IdempotencyAssessment(
            strategy=f"{prefix}_upsert_missing_keys",
            replay_safe=False,
            supports_transactional_rollback=tx_rollback,
            notes="Upsert without conflict key fields cannot guarantee idempotent replay.",
        )

    # insert_only
    if conflict_behavior == "skip":
        has_unique_mapped_key = False
        if destination_fields is not None:
            mapped_set = set(mapped_dest_columns or [])
            has_unique_mapped_key = any(
                (
                    f.primaryKey
                    or f.uniqueKey
                    or (connector_type == "MongoDB" and f.fieldPath == "_id")
                )
                and (not mapped_set or f.fieldPath in mapped_set)
                for f in destination_fields
            )
        if has_unique_mapped_key:
            return IdempotencyAssessment(
                strategy=f"{prefix}_insert_skip_unique",
                replay_safe=True,
                supports_transactional_rollback=tx_rollback,
                notes=(
                    "insert_only with conflictBehavior='skip' and a mapped PK/unique key "
                    "deduplicates replayed batches cleanly."
                ),
            )
        return IdempotencyAssessment(
            strategy=f"{prefix}_insert_skip_no_unique_key",
            replay_safe=False,
            supports_transactional_rollback=tx_rollback,
            notes=(
                "insert_only with conflictBehavior='skip' lacks a mapped PK/unique constraint; "
                "replaying an ambiguous batch could insert duplicate rows."
            ),
        )

    return IdempotencyAssessment(
        strategy=f"{prefix}_insert_fail_non_idempotent",
        replay_safe=False,
        supports_transactional_rollback=tx_rollback,
        notes=(
            "insert_only with conflictBehavior='fail' cannot safely replay if a write outcome is "
            "ambiguous without modifying write semantics."
        ),
    )


def compute_snapshot_fingerprint(execution_snapshot: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of an execution snapshot."""
    encoded = json.dumps(
        execution_snapshot,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_checkpoint_idempotency_key(
    *,
    run_id: str,
    sequence_no: int,
    snapshot_fingerprint: str,
    source_boundary: dict[str, Any],
) -> str:
    """Derive a stable SHA-256 idempotency identity for a batch checkpoint."""
    canonical = json.dumps(
        {
            "runId": run_id,
            "sequenceNo": sequence_no,
            "snapshotFingerprint": snapshot_fingerprint,
            "sourceBoundary": source_boundary,
        },
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _serialize_scalar_for_boundary(value: Any) -> Any:
    """Convert scalar cursor/PK values into secret-free JSON-safe scalars."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value.astimezone(value.tzinfo) if value.tzinfo else value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        if value == 0:
            return "0"
        formatted = format(value.normalize(), "f")
        return formatted if formatted != "-0" else "0"
    if isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def build_batch_source_boundary(
    *,
    sync_mode: str,
    connector_type: ConnectorType,
    batch: list[dict[str, Any]],
    source_pk_fields: list[str],
    cursor_field_path: str | None = None,
    cursor_strategy: str | None = None,
    cursor_canonical_type: CanonicalFieldType | None = None,
) -> dict[str, Any]:
    """Build a bounded, row-payload-free source boundary for safe batch resumption."""
    if not batch:
        return {"boundaryKind": "empty", "rowCount": 0}

    last_row = batch[-1]
    boundary: dict[str, Any] = {
        "rowCount": len(batch),
        "syncMode": sync_mode,
        "connectorType": connector_type,
    }

    # Include keyset PK / _id resume tuple strictly using scalar identifiers (no sensitive columns)
    key_fields: list[str] = []
    if sync_mode == "incremental" and cursor_field_path is not None:
        key_fields.append(cursor_field_path)
    if connector_type == "MongoDB":
        if "_id" in last_row and "_id" not in key_fields:
            key_fields.append("_id")
    else:
        for pk in source_pk_fields:
            if pk in last_row and pk not in key_fields:
                key_fields.append(pk)

    if (
        sync_mode == "incremental"
        and cursor_field_path
        and cursor_canonical_type
        and cursor_strategy
    ):
        min_c: CursorScalarValue | None = None
        max_c: CursorScalarValue | None = None
        for row in batch:
            raw = read_row_cursor_value(row, cursor_field_path)
            parsed = parse_cursor_scalar(
                raw,
                strategy=cursor_strategy,  # type: ignore[arg-type]
                canonical_type=cursor_canonical_type,
                phase="extract",
            )
            if min_c is None or compare_cursor_values(parsed, min_c) < 0:
                min_c = parsed
            if max_c is None or compare_cursor_values(parsed, max_c) > 0:
                max_c = parsed
        boundary["cursorFieldPath"] = cursor_field_path
        boundary["cursorCanonicalType"] = cursor_canonical_type
        if min_c is not None:
            boundary["minCursorValue"] = serialize_cursor_scalar(
                min_c, canonical_type=cursor_canonical_type
            )
        if max_c is not None:
            boundary["maxCursorValue"] = serialize_cursor_scalar(
                max_c, canonical_type=cursor_canonical_type
            )

    if key_fields and all(last_row.get(k) is not None for k in key_fields):
        # Record keyset tuple only if the boundary represents a deterministic ordering stream
        if sync_mode == "full" and connector_type == "PostgreSQL" and not source_pk_fields:
            boundary["boundaryKind"] = "unkeyed_full_non_resumable"
        elif connector_type == "MongoDB" and "_id" not in key_fields and sync_mode == "full":
            boundary["boundaryKind"] = "unkeyed_full_non_resumable"
        else:
            boundary["boundaryKind"] = "keyset"
            boundary["keyFields"] = key_fields
            boundary["lastKeyValues"] = [
                _serialize_scalar_for_boundary(last_row.get(k)) for k in key_fields
            ]
    elif sync_mode == "incremental" and cursor_field_path and "maxCursorValue" in boundary:
        # Fallback for unkeyed SQL source: only safely resumable if destination write is idempotent
        boundary["boundaryKind"] = "cursor_inclusive"
    else:
        boundary["boundaryKind"] = "non_resumable"

    return boundary


def parse_resume_keyset_values(
    *,
    boundary: dict[str, Any],
    source_fields_by_path: dict[str, SchemaFieldResponse],
) -> tuple[list[str], list[Any]] | None:
    """Rehydrate typed Python scalars from a keyset source_boundary for parameterized SQL/Mongo."""
    if boundary.get("boundaryKind") != "keyset":
        return None
    fields = boundary.get("keyFields")
    raw_vals = boundary.get("lastKeyValues")
    if not isinstance(fields, list) or not isinstance(raw_vals, list):
        return None
    if not fields or len(fields) != len(raw_vals):
        return None

    typed_vals: list[Any] = []
    for fpath, raw in zip(fields, raw_vals, strict=True):
        if not isinstance(fpath, str) or raw is None:
            return None
        field_meta = source_fields_by_path.get(fpath)
        if field_meta is None:
            return None
        ctype = field_meta.canonicalType
        if ctype == "datetime":
            typed_vals.append(
                parse_cursor_scalar(raw, strategy="timestamp", canonical_type="datetime")
            )
        elif ctype == "date":
            typed_vals.append(parse_cursor_scalar(raw, strategy="timestamp", canonical_type="date"))
        elif ctype == "integer":
            typed_vals.append(
                parse_cursor_scalar(raw, strategy="monotonic_id", canonical_type="integer")
            )
        elif ctype == "number":
            typed_vals.append(
                parse_cursor_scalar(raw, strategy="monotonic_id", canonical_type="number")
            )
        else:
            typed_vals.append(raw)
    return list(fields), typed_vals


def classify_execution_failure(
    exc: BaseException,
    *,
    phase: SyncRunErrorPhase,
    write_in_flight: bool = False,
    connector_type: ConnectorType | None = None,
    commit_per_batch: bool = True,
) -> FailureClassification:
    """Classify runtime exceptions into retryable, non_retryable, ambiguous, or cancelled."""
    if isinstance(exc, asyncio.CancelledError):
        return FailureClassification(
            category="cancelled",
            error_code="RUN_CANCELLED",
            message="Pipeline execution was cancelled.",
            phase=phase,
        )

    if isinstance(exc, TimeoutError):
        if write_in_flight:
            return FailureClassification(
                category="ambiguous",
                error_code="AMBIGUOUS_WRITE_OUTCOME",
                message=(
                    f"Destination write timed out during '{phase}' phase after dispatch; "
                    "commit status cannot be proven without reconciliation."
                ),
                phase="write",
                is_ambiguous=True,
            )
        return FailureClassification(
            category="retryable",
            error_code="TIMEOUT",
            message=f"Transient timeout during '{phase}' phase.",
            phase=phase,
        )

    if isinstance(exc, SyncExecutionError):
        code = exc.error_code
        effective_phase = exc.phase or phase
        msg = exc.message

        if write_in_flight:
            if code in _CONFIRMED_ROLLBACK_WRITE_CODES:
                return FailureClassification(
                    category="retryable",
                    error_code=code,
                    message=msg,
                    phase="write",
                )
            if code in _AMBIGUOUS_WRITE_CODES:
                # Single-tx PG rolls back un-committed session atomically unless exit commit failed
                if connector_type == "PostgreSQL" and not commit_per_batch and phase == "write":
                    return FailureClassification(
                        category="retryable",
                        error_code=code,
                        message=msg,
                        phase="write",
                    )
                return FailureClassification(
                    category="ambiguous",
                    error_code="AMBIGUOUS_WRITE_OUTCOME",
                    message=(
                        f"{msg} Write acknowledgment was lost while batch write was in flight; "
                        "outcome requires idempotent replay or operator inspection."
                    ),
                    phase="write",
                    is_ambiguous=True,
                )

        if code in _NON_RETRYABLE_CODES:
            return FailureClassification(
                category="non_retryable",
                error_code=code,
                message=msg,
                phase=effective_phase,
            )
        if code in _RETRYABLE_PREWRITE_CODES:
            return FailureClassification(
                category="retryable",
                error_code=code,
                message=msg,
                phase=effective_phase,
            )
        return FailureClassification(
            category="non_retryable",
            error_code=code,
            message=msg,
            phase=effective_phase,
        )

    # Unexpected Python exception
    return FailureClassification(
        category="ambiguous" if write_in_flight else "non_retryable",
        error_code="AMBIGUOUS_WRITE_OUTCOME" if write_in_flight else "EXECUTION_FAILED",
        message=(
            "Unexpected interruption while batch write was in flight."
            if write_in_flight
            else str(exc) or "Unexpected error during execution."
        ),
        phase=phase,
        is_ambiguous=write_in_flight,
    )


def compute_retry_delay_seconds(attempt: int, policy: RetryPolicy) -> float:
    """Compute bounded exponential backoff delay in seconds with small jitter."""
    exponent = max(0, attempt - 1)
    raw_delay = policy.base_delay_seconds * (policy.multiplier**exponent)
    capped = min(policy.max_delay_seconds, raw_delay)
    if policy.jitter_ratio > 0 and capped > 0:
        jitter_span = capped * policy.jitter_ratio
        capped = max(0.01, capped + random.uniform(-jitter_span, jitter_span))  # noqa: S311
        capped = min(policy.max_delay_seconds, capped)
    return round(capped, 3)


async def sleep_with_cancellation(delay_seconds: float, cancel_event: asyncio.Event) -> bool:
    """Sleep up to delay_seconds, returning False immediately if cancelled."""
    if cancel_event.is_set():
        return False
    if delay_seconds <= 0:
        return not cancel_event.is_set()
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=delay_seconds)
        return False
    except TimeoutError:
        return not cancel_event.is_set()


def reconstruct_counters_from_checkpoints(
    checkpoints: list[SyncCheckpointResponse],
) -> SyncRunCounters:
    """Derive truthful run counters strictly from persisted checkpoint rows."""
    extracted = 0
    transformed = 0
    inserted = 0
    updated = 0
    skipped = 0
    failed = 0
    batches_completed = 0

    for cp in checkpoints:
        if cp.checkpointState == "committed":
            extracted += cp.rowsExtracted
            transformed += cp.rowsTransformed
            inserted += cp.rowsInserted
            updated += cp.rowsUpdated
            skipped += cp.rowsSkipped
            batches_completed += 1
        elif cp.checkpointState in ("failed", "ambiguous", "retry_pending"):
            failed += cp.rowsFailed

    return SyncRunCounters(
        rowsExtracted=extracted,
        rowsTransformed=transformed,
        rowsInserted=inserted,
        rowsUpdated=updated,
        rowsSkipped=skipped,
        rowsFailed=failed,
        batchesCompleted=batches_completed,
    )


def summarize_checkpoint_states(
    checkpoints: list[SyncCheckpointResponse],
) -> SyncCheckpointStateCounts:
    """Compute grouped state breakdown from an ordered checkpoint list."""
    counts = {
        "pending": 0,
        "processing": 0,
        "committed": 0,
        "failed": 0,
        "retry_pending": 0,
        "ambiguous": 0,
    }
    for cp in checkpoints:
        if cp.checkpointState in counts:
            counts[cp.checkpointState] += 1
    return SyncCheckpointStateCounts(
        pending=counts["pending"],
        processing=counts["processing"],
        committed=counts["committed"],
        failed=counts["failed"],
        retryPending=counts["retry_pending"],
        ambiguous=counts["ambiguous"],
    )


def assess_run_recovery(
    *,
    run: SyncRunResponse,
    checkpoints: list[SyncCheckpointResponse],
    pipeline: PipelineResponse | None,
    idempotency: IdempotencyAssessment,
    destination_connector_type: ConnectorType | None,
    cursor_canonical_type: CanonicalFieldType | None = None,
) -> RecoveryAssessment:
    """Evaluate whether a run can safely resume from persisted checkpoints or needs intervention."""
    ordered = sorted(checkpoints, key=lambda c: c.sequenceNo)
    committed = [c for c in ordered if c.checkpointState == "committed"]
    ambiguous = [c for c in ordered if c.checkpointState in ("ambiguous", "processing")]
    retry_pending = [c for c in ordered if c.checkpointState == "retry_pending"]
    failed_cps = [c for c in ordered if c.checkpointState == "failed"]

    counters = reconstruct_counters_from_checkpoints(ordered)
    last_committed = committed[-1] if committed else None
    last_committed_seq = last_committed.sequenceNo if last_committed else 0

    # Reconstruct committed cursor high-water mark from committed checkpoints ONLY
    committed_max_cursor: CursorScalarValue | None = None
    if run.syncMode == "incremental" and run.cursorStrategy and cursor_canonical_type:
        for cp in committed:
            raw_max = cp.sourceBoundary.get("maxCursorValue")
            if raw_max is not None:
                parsed = parse_cursor_scalar(
                    raw_max,
                    strategy=run.cursorStrategy,
                    canonical_type=cursor_canonical_type,
                    phase="plan",
                )
                if (
                    committed_max_cursor is None
                    or compare_cursor_values(parsed, committed_max_cursor) > 0
                ):
                    committed_max_cursor = parsed

    if pipeline is None or pipeline.status == "archived":
        return RecoveryAssessment(
            can_resume=False,
            can_abort=run.status in ("intervention_required", "retrying", "recovering"),
            requires_intervention=bool(ambiguous),
            replay_safe=idempotency.replay_safe,
            blocking_reason="Pipeline no longer exists or is archived and immutable.",
            idempotency_mode=idempotency.strategy,
            reconstructed_counters=counters,
            last_committed_sequence=last_committed_seq,
            resume_from_sequence=last_committed_seq,
            next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
            resume_boundary=last_committed.sourceBoundary if last_committed else None,
            committed_max_cursor=committed_max_cursor,
            ambiguous_checkpoints=ambiguous,
        )

    if destination_connector_type not in ("PostgreSQL", "MongoDB"):
        return RecoveryAssessment(
            can_resume=False,
            can_abort=run.status in ("intervention_required", "retrying", "recovering"),
            requires_intervention=bool(ambiguous),
            replay_safe=False,
            blocking_reason=(
                f"Connector '{destination_connector_type}' is not live-verified for checkpoint "
                "recovery."
            ),
            idempotency_mode=idempotency.strategy,
            reconstructed_counters=counters,
            last_committed_sequence=last_committed_seq,
            resume_from_sequence=last_committed_seq,
            next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
            resume_boundary=None,
            committed_max_cursor=committed_max_cursor,
            ambiguous_checkpoints=ambiguous,
        )

    # Check if run can replay/resume
    if run.status in ("completed", "cancelled"):
        return RecoveryAssessment(
            can_resume=False,
            can_abort=False,
            requires_intervention=False,
            replay_safe=idempotency.replay_safe,
            blocking_reason=f"Run is already terminal ('{run.status}').",
            idempotency_mode=idempotency.strategy,
            reconstructed_counters=counters,
            last_committed_sequence=last_committed_seq,
            resume_from_sequence=last_committed_seq,
            next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
            resume_boundary=None,
            committed_max_cursor=committed_max_cursor,
            ambiguous_checkpoints=ambiguous,
        )

    if ambiguous and not idempotency.replay_safe:
        return RecoveryAssessment(
            can_resume=False,
            can_abort=True,
            requires_intervention=True,
            replay_safe=False,
            blocking_reason=(
                f"Batch #{ambiguous[0].sequenceNo} has an ambiguous write outcome under "
                f"non-idempotent strategy '{idempotency.strategy}'. Automatic or manual replay "
                "cannot guarantee duplicate freedom."
            ),
            idempotency_mode=idempotency.strategy,
            reconstructed_counters=counters,
            last_committed_sequence=last_committed_seq,
            resume_from_sequence=last_committed_seq,
            next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
            resume_boundary=last_committed.sourceBoundary if last_committed else None,
            committed_max_cursor=committed_max_cursor,
            ambiguous_checkpoints=ambiguous,
        )

    # For resumable runs with committed batches (or ambiguous/retry_pending with safe replay),
    # verify source continuation boundary from last committed checkpoint (if any)
    if last_committed is not None:
        bkind = last_committed.sourceBoundary.get("boundaryKind")
        if (
            bkind == "unkeyed_full_non_resumable"
            or (bkind == "cursor_inclusive" and not idempotency.replay_safe)
            or bkind == "non_resumable"
        ):
            return RecoveryAssessment(
                can_resume=False,
                can_abort=run.status in ("intervention_required", "retrying", "recovering"),
                requires_intervention=True,
                replay_safe=idempotency.replay_safe,
                blocking_reason=(
                    "Source object lacks a deterministic primary/unique keyset boundary for safe "
                    "mid-run resumption."
                ),
                idempotency_mode=idempotency.strategy,
                reconstructed_counters=counters,
                last_committed_sequence=last_committed_seq,
                resume_from_sequence=last_committed_seq,
                next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
                resume_boundary=last_committed.sourceBoundary,
                committed_max_cursor=committed_max_cursor,
                ambiguous_checkpoints=ambiguous,
            )

    # Check if run failed with a strictly non-retryable data/mapping error unless resolved
    if run.status == "failed" and failed_cps and not retry_pending and not ambiguous:
        last_failed = failed_cps[-1]
        if last_failed.errorCode in _NON_RETRYABLE_CODES:
            return RecoveryAssessment(
                can_resume=False,
                can_abort=False,
                requires_intervention=False,
                replay_safe=idempotency.replay_safe,
                blocking_reason=(
                    f"Run failed on non-retryable error '{last_failed.errorCode}' at batch "
                    f"#{last_failed.sequenceNo}."
                ),
                idempotency_mode=idempotency.strategy,
                reconstructed_counters=counters,
                last_committed_sequence=last_committed_seq,
                resume_from_sequence=last_committed_seq,
                next_sequence_no=(ordered[-1].sequenceNo + 1) if ordered else 1,
                resume_boundary=last_committed.sourceBoundary if last_committed else None,
                committed_max_cursor=committed_max_cursor,
                ambiguous_checkpoints=ambiguous,
            )

    # If single-transaction deferred mode committed nothing yet and failed/crashed -> fresh start
    # Next sequence resumes at retry/ambiguous checkpoint if replaying that batch, else seq+1
    replay_target = ambiguous[0] if ambiguous else (retry_pending[0] if retry_pending else None)
    next_seq = (
        replay_target.sequenceNo
        if replay_target
        else ((ordered[-1].sequenceNo + 1) if ordered else 1)
    )

    return RecoveryAssessment(
        can_resume=True,
        can_abort=run.status in ("intervention_required", "retrying", "recovering"),
        requires_intervention=bool(ambiguous),
        replay_safe=idempotency.replay_safe,
        blocking_reason=None,
        idempotency_mode=idempotency.strategy,
        reconstructed_counters=counters,
        last_committed_sequence=last_committed_seq,
        resume_from_sequence=last_committed_seq,
        next_sequence_no=next_seq,
        resume_boundary=last_committed.sourceBoundary if last_committed else None,
        committed_max_cursor=committed_max_cursor,
        ambiguous_checkpoints=ambiguous,
    )
