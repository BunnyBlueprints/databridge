"""Deterministic incremental cursor parsing, comparison, tie-handling, and fingerprinting."""

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.schemas.pipelines import IncrementalCursorStrategy, PipelineResponse
from app.schemas.schemas import CanonicalFieldType
from app.services.execution.errors import SyncExecutionError

CursorScalarValue = datetime | date | int | Decimal
CursorOperator = Literal[">=", ">"]

_TIMESTAMP_TYPES: frozenset[CanonicalFieldType] = frozenset({"datetime", "date"})
_MONOTONIC_TYPES: frozenset[CanonicalFieldType] = frozenset({"integer", "number"})


@dataclass(frozen=True)
class IncrementalCursorWindow:
    """Resolved incremental extraction filter & boundary state captured at run start."""

    strategy: IncrementalCursorStrategy
    canonical_type: CanonicalFieldType
    field_path: str
    lookback_window_seconds: int
    cursor_config_fingerprint: str
    prior_committed_cursor: CursorScalarValue | None
    prior_committed_cursor_str: str | None
    initial_cursor: CursorScalarValue | None
    initial_cursor_str: str | None
    filter_operator: CursorOperator | None
    filter_bound: CursorScalarValue | None
    filter_bound_str: str | None

    @property
    def is_first_run(self) -> bool:
        """True when no prior committed cursor has succeeded for this pipeline."""
        return self.prior_committed_cursor is None


def compute_cursor_config_fingerprint(pipeline: PipelineResponse) -> str:
    """Hash pipeline stream, cursor, and destination write identity into SHA-256 hex."""
    cfg = pipeline.syncConfig
    canonical = {
        "sourceConnectionId": str(pipeline.sourceConnectionId),
        "sourceObjectKey": pipeline.sourceObjectKey,
        "destinationConnectionId": str(pipeline.destinationConnectionId),
        "destinationObjectKey": pipeline.destinationObjectKey,
        "mappingId": str(pipeline.mappingId),
        "cursorFieldPath": cfg.cursorFieldPath,
        "cursorStrategy": cfg.cursorStrategy,
        "writeStrategy": pipeline.writeStrategy,
        "conflictKeyFields": sorted(pipeline.writeConfig.conflictKeyFields),
        "conflictBehavior": pipeline.writeConfig.conflictBehavior,
    }
    encoded = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_cursor_field_compatibility(
    *,
    strategy: IncrementalCursorStrategy,
    canonical_type: CanonicalFieldType,
    nullable: bool,
    field_path: str,
) -> None:
    """Verify field canonical type and nullability satisfy safe cursor progression."""
    if strategy == "timestamp" and canonical_type not in _TIMESTAMP_TYPES:
        raise SyncExecutionError(
            error_code="CURSOR_TYPE_INCOMPATIBLE",
            message=(
                f"Cursor field '{field_path}' has canonical type '{canonical_type}', "
                "which is incompatible with 'timestamp' cursor strategy."
            ),
            phase="plan",
        )
    if strategy == "monotonic_id":
        if canonical_type not in _MONOTONIC_TYPES:
            raise SyncExecutionError(
                error_code="CURSOR_TYPE_INCOMPATIBLE",
                message=(
                    f"Cursor field '{field_path}' has canonical type '{canonical_type}', "
                    "which is incompatible with 'monotonic_id' cursor strategy."
                ),
                phase="plan",
            )
        if nullable:
            raise SyncExecutionError(
                error_code="NULLABLE_MONOTONIC_CURSOR_UNSUPPORTED",
                message=(
                    f"Monotonic ID cursor field '{field_path}' must be non-nullable to "
                    "guarantee safe ordered progression."
                ),
                phase="plan",
            )


def parse_cursor_scalar(
    raw_value: Any,
    *,
    strategy: IncrementalCursorStrategy,
    canonical_type: CanonicalFieldType,
    phase: Literal["plan", "extract"] = "extract",
) -> CursorScalarValue:
    """Strictly parse and normalize a cursor value without lossy floating-point coercion."""
    if raw_value is None:
        raise SyncExecutionError(
            error_code="NULL_CURSOR_VALUE",
            message="Incremental cursor value must not be NULL.",
            phase=phase,
        )
    if isinstance(raw_value, bool):
        raise SyncExecutionError(
            error_code="INVALID_CURSOR_VALUE",
            message="Incremental cursor value cannot be a boolean.",
            phase=phase,
        )

    if strategy == "timestamp":
        if canonical_type == "datetime":
            if isinstance(raw_value, datetime):
                return (
                    raw_value.astimezone(UTC) if raw_value.tzinfo else raw_value.replace(tzinfo=UTC)
                )
            if isinstance(raw_value, date):
                return datetime(raw_value.year, raw_value.month, raw_value.day, tzinfo=UTC)
            if isinstance(raw_value, str):
                text = raw_value.strip()
                if not text:
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Timestamp cursor string must not be empty.",
                        phase=phase,
                    )
                norm = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
                try:
                    parsed = datetime.fromisoformat(norm)
                except ValueError as exc:
                    try:
                        d_parsed = date.fromisoformat(text)
                        return datetime(d_parsed.year, d_parsed.month, d_parsed.day, tzinfo=UTC)
                    except ValueError:
                        raise SyncExecutionError(
                            error_code="INVALID_CURSOR_VALUE",
                            message="Invalid ISO-8601 datetime cursor value.",
                            phase=phase,
                        ) from exc
                return (
                    parsed.astimezone(UTC)
                    if parsed.tzinfo is not None
                    else parsed.replace(tzinfo=UTC)
                )
            raise SyncExecutionError(
                error_code="INVALID_CURSOR_VALUE",
                message=(
                    "Timestamp cursor expected datetime/ISO string, got "
                    f"{type(raw_value).__name__}."
                ),
                phase=phase,
            )

        if canonical_type == "date":
            if isinstance(raw_value, datetime):
                dt_utc = (
                    raw_value.astimezone(UTC)
                    if raw_value.tzinfo is not None
                    else raw_value.replace(tzinfo=UTC)
                )
                return dt_utc.date()
            if isinstance(raw_value, date):
                return raw_value
            if isinstance(raw_value, str):
                text = raw_value.strip()
                if not text:
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Date cursor string must not be empty.",
                        phase=phase,
                    )
                try:
                    return date.fromisoformat(text)
                except ValueError:
                    norm = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
                    try:
                        dt = datetime.fromisoformat(norm)
                        dt_utc = (
                            dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
                        )
                        return dt_utc.date()
                    except ValueError as exc:
                        raise SyncExecutionError(
                            error_code="INVALID_CURSOR_VALUE",
                            message="Invalid ISO-8601 date cursor value.",
                            phase=phase,
                        ) from exc
            raise SyncExecutionError(
                error_code="INVALID_CURSOR_VALUE",
                message=f"Date cursor expected date/ISO string, got {type(raw_value).__name__}.",
                phase=phase,
            )

    if strategy == "monotonic_id":
        if canonical_type == "integer":
            if isinstance(raw_value, int):
                return raw_value
            if isinstance(raw_value, Decimal):
                if not raw_value.is_finite() or raw_value != raw_value.to_integral_value():
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Integer cursor value must be an exact whole integer.",
                        phase=phase,
                    )
                return int(raw_value)
            if isinstance(raw_value, float):
                raise SyncExecutionError(
                    error_code="INVALID_CURSOR_VALUE",
                    message=(
                        "Integer cursor cannot accept floating-point input to prevent "
                        "precision loss."
                    ),
                    phase=phase,
                )
            if isinstance(raw_value, str):
                text = raw_value.strip()
                if not text:
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Integer cursor string must not be empty.",
                        phase=phase,
                    )
                try:
                    return int(text)
                except ValueError:
                    try:
                        dec = Decimal(text)
                    except InvalidOperation as exc:
                        raise SyncExecutionError(
                            error_code="INVALID_CURSOR_VALUE",
                            message="Invalid integer cursor value.",
                            phase=phase,
                        ) from exc
                    if not dec.is_finite() or dec != dec.to_integral_value():
                        raise SyncExecutionError(
                            error_code="INVALID_CURSOR_VALUE",
                            message="Integer cursor string must represent a whole integer.",
                            phase=phase,
                        ) from None
                    return int(dec)
            raise SyncExecutionError(
                error_code="INVALID_CURSOR_VALUE",
                message=f"Integer cursor expected int/string, got {type(raw_value).__name__}.",
                phase=phase,
            )

        if canonical_type == "number":
            if isinstance(raw_value, int):
                return Decimal(raw_value)
            if isinstance(raw_value, Decimal):
                if not raw_value.is_finite():
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Numeric cursor Decimal must be finite.",
                        phase=phase,
                    )
                return raw_value
            if isinstance(raw_value, float):
                if not math.isfinite(raw_value):
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Numeric cursor value must be finite.",
                        phase=phase,
                    )
                return Decimal(str(raw_value))
            if isinstance(raw_value, str):
                text = raw_value.strip()
                if not text:
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Numeric cursor string must not be empty.",
                        phase=phase,
                    )
                try:
                    dec = Decimal(text)
                except InvalidOperation as exc:
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Invalid numeric cursor value.",
                        phase=phase,
                    ) from exc
                if not dec.is_finite():
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Numeric cursor value must be finite.",
                        phase=phase,
                    )
                return dec
            raise SyncExecutionError(
                error_code="INVALID_CURSOR_VALUE",
                message=(
                    f"Numeric cursor expected int/Decimal/string, got {type(raw_value).__name__}."
                ),
                phase=phase,
            )

    raise SyncExecutionError(
        error_code="CURSOR_TYPE_INCOMPATIBLE",
        message=(
            f"Unsupported strategy '{strategy}' and canonical type '{canonical_type}' combination."
        ),
        phase=phase,
    )


def serialize_cursor_scalar(
    value: CursorScalarValue,
    *,
    canonical_type: CanonicalFieldType,
) -> str:
    """Serialize a normalized cursor value into canonical lossless text."""
    if canonical_type == "datetime":
        if not isinstance(value, datetime):
            raise ValueError("Expected datetime for datetime cursor serialization.")
        normalized = (
            value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
        )
        return normalized.isoformat()
    if canonical_type == "date":
        if isinstance(value, datetime):
            return value.astimezone(UTC).date().isoformat()
        if not isinstance(value, date):
            raise ValueError("Expected date for date cursor serialization.")
        return value.isoformat()
    if canonical_type == "integer":
        return str(int(value))
    if isinstance(value, Decimal):
        if value == 0:
            return "0"
        formatted = format(value.normalize(), "f")
        return formatted if formatted != "-0" else "0"
    return str(value)


def compare_cursor_values(left: CursorScalarValue, right: CursorScalarValue) -> int:
    """Compare two same-type normalized cursor scalars (-1, 0, 1)."""
    if left < right:  # type: ignore[operator]
        return -1
    if left > right:  # type: ignore[operator]
        return 1
    return 0


def read_row_cursor_value(row: dict[str, Any], field_path: str) -> Any:
    """Read a cursor field path (flat SQL column or dotted Mongo nested path) from a row."""
    if field_path in row:
        return row[field_path]
    if "." not in field_path:
        return None
    current: Any = row
    for part in field_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def build_incremental_extraction_window(
    *,
    pipeline: PipelineResponse,
    cursor_canonical_type: CanonicalFieldType,
    stored_cursor_raw: str | None,
    lookback_window_seconds: int,
    cursor_config_fingerprint: str,
) -> IncrementalCursorWindow:
    """Compute bounded filter operator & anchor from persisted cursor or initial config."""
    cfg = pipeline.syncConfig
    if not cfg.cursorFieldPath or not cfg.cursorStrategy:
        raise SyncExecutionError(
            error_code="INCREMENTAL_CURSOR_REQUIRED",
            message="Incremental execution requires cursorFieldPath and cursorStrategy.",
            phase="plan",
        )

    prior_val: CursorScalarValue | None = None
    prior_str: str | None = None
    if stored_cursor_raw is not None:
        prior_val = parse_cursor_scalar(
            stored_cursor_raw,
            strategy=cfg.cursorStrategy,
            canonical_type=cursor_canonical_type,
            phase="plan",
        )
        prior_str = serialize_cursor_scalar(prior_val, canonical_type=cursor_canonical_type)

    initial_val: CursorScalarValue | None = None
    initial_str: str | None = None
    if cfg.initialCursorValue is not None:
        initial_val = parse_cursor_scalar(
            cfg.initialCursorValue,
            strategy=cfg.cursorStrategy,
            canonical_type=cursor_canonical_type,
            phase="plan",
        )
        initial_str = serialize_cursor_scalar(initial_val, canonical_type=cursor_canonical_type)

    filter_op: CursorOperator | None = None
    filter_bound: CursorScalarValue | None = None
    filter_bound_str: str | None = None

    if prior_val is not None:
        if cfg.cursorStrategy == "timestamp":
            # Always use >= on timestamp (even lookback=0) so timestamp ties never skip records.
            filter_op = ">="
            if lookback_window_seconds > 0:
                if cursor_canonical_type == "date" and not isinstance(prior_val, datetime):
                    base_dt = datetime(prior_val.year, prior_val.month, prior_val.day, tzinfo=UTC)
                    filter_bound = (base_dt - timedelta(seconds=lookback_window_seconds)).date()
                elif isinstance(prior_val, datetime):
                    filter_bound = prior_val - timedelta(seconds=lookback_window_seconds)
                else:
                    filter_bound = prior_val
            else:
                filter_bound = prior_val
        else:
            filter_op = ">"
            filter_bound = prior_val
    elif initial_val is not None:
        filter_op = ">="
        filter_bound = initial_val

    if filter_bound is not None:
        filter_bound_str = serialize_cursor_scalar(
            filter_bound,
            canonical_type=cursor_canonical_type,
        )

    return IncrementalCursorWindow(
        strategy=cfg.cursorStrategy,
        canonical_type=cursor_canonical_type,
        field_path=cfg.cursorFieldPath,
        lookback_window_seconds=lookback_window_seconds,
        cursor_config_fingerprint=cursor_config_fingerprint,
        prior_committed_cursor=prior_val,
        prior_committed_cursor_str=prior_str,
        initial_cursor=initial_val,
        initial_cursor_str=initial_str,
        filter_operator=filter_op,
        filter_bound=filter_bound,
        filter_bound_str=filter_bound_str,
    )


def compute_next_committed_cursor(
    *,
    prior_val: CursorScalarValue | None,
    observed_max_val: CursorScalarValue | None,
    canonical_type: CanonicalFieldType,
) -> tuple[str | None, bool]:
    """Compute monotonic non-regressing cursor string and whether it advanced."""
    prior_str = (
        serialize_cursor_scalar(prior_val, canonical_type=canonical_type)
        if prior_val is not None
        else None
    )
    if observed_max_val is None:
        return prior_str, False

    if prior_val is None or compare_cursor_values(observed_max_val, prior_val) > 0:
        next_str = serialize_cursor_scalar(observed_max_val, canonical_type=canonical_type)
        return next_str, next_str != prior_str

    return prior_str, False
