"""Strict identifier validation and SQL/MongoDB dialect quoting helpers."""

import re
from typing import Literal

from app.services.execution.errors import SyncExecutionError

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$-]{0,127}$")
_SAFE_MONGO_FIELD_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")
_FORBIDDEN_FIELDS = frozenset({"__proto__", "constructor", "prototype"})


def _validate_sql_segment(segment: str, *, label: str) -> str:
    cleaned = segment.strip()
    if not cleaned or "\x00" in cleaned or not _SAFE_SEGMENT_RE.match(cleaned):
        raise SyncExecutionError(
            error_code="INVALID_IDENTIFIER",
            message=f"Unsafe or malformed SQL {label} identifier.",
            phase="plan",
        )
    return cleaned


def quote_sql_identifier(segment: str, *, dialect: Literal["postgresql", "mysql"]) -> str:
    """Validate and safely quote a single SQL column/table/schema identifier segment."""
    safe = _validate_sql_segment(segment, label="identifier")
    if dialect == "postgresql":
        escaped = safe.replace('"', '""')
        return f'"{escaped}"'
    escaped = safe.replace("`", "``")
    return f"`{escaped}`"


def parse_and_quote_sql_object(
    object_key: str,
    *,
    dialect: Literal["postgresql", "mysql"],
) -> str:
    """Validate a qualified SQL object key (`schema.table` or `table`) and quote each segment."""
    if not object_key or "\x00" in object_key:
        raise SyncExecutionError(
            error_code="INVALID_IDENTIFIER",
            message="Object key is empty or contains invalid characters.",
            phase="plan",
        )
    parts = object_key.strip().split(".")
    if len(parts) == 1:
        return quote_sql_identifier(parts[0], dialect=dialect)
    if len(parts) == 2:
        schema_q = quote_sql_identifier(parts[0], dialect=dialect)
        table_q = quote_sql_identifier(parts[1], dialect=dialect)
        return f"{schema_q}.{table_q}"
    raise SyncExecutionError(
        error_code="INVALID_IDENTIFIER",
        message="SQL object key must have at most two dot-delimited identifier parts.",
        phase="plan",
    )


def validate_mongo_collection_name(collection_name: str) -> str:
    """Validate a MongoDB destination/source collection name safely."""
    cleaned = collection_name.strip()
    if (
        not cleaned
        or len(cleaned) > 128
        or "\x00" in cleaned
        or cleaned.startswith("system.")
        or "$" in cleaned
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise SyncExecutionError(
            error_code="INVALID_IDENTIFIER",
            message="Invalid or restricted MongoDB collection name.",
            phase="plan",
        )
    return cleaned


def validate_mongo_field_path(field_path: str) -> list[str]:
    """Validate a dotted MongoDB field path, rejecting '$' operators and prototype keys."""
    if not field_path or "\x00" in field_path:
        raise SyncExecutionError(
            error_code="INVALID_IDENTIFIER",
            message="Field path cannot be empty or contain NUL bytes.",
            phase="plan",
        )
    segments = field_path.strip().split(".")
    if len(segments) > 12:
        raise SyncExecutionError(
            error_code="INVALID_IDENTIFIER",
            message="MongoDB nested field path exceeds maximum depth of 12.",
            phase="plan",
        )
    validated: list[str] = []
    for seg in segments:
        if (
            not seg
            or seg.startswith("$")
            or seg in _FORBIDDEN_FIELDS
            or not _SAFE_MONGO_FIELD_SEG_RE.match(seg)
        ):
            raise SyncExecutionError(
                error_code="INVALID_IDENTIFIER",
                message=f"Unsafe MongoDB field segment in path '{field_path}'.",
                phase="plan",
            )
        validated.append(seg)
    return validated
