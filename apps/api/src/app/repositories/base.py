"""Base repository conventions for parameterized async PostgreSQL access."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import psycopg.errors
import psycopg_pool

from app.db.errors import (
    DatabaseConflictError,
    DatabaseConstraintError,
    DatabaseError,
    DatabaseTimeoutError,
    DatabaseUnavailableError,
)
from app.db.pool import DatabaseManager

_UNIQUE_CONSTRAINT_MESSAGES: dict[str, tuple[str, str]] = {
    "uq_connections_lower_name": (
        "DUPLICATE_CONNECTION",
        "A connection with this name already exists.",
    ),
    "uq_mappings_lower_name": (
        "DUPLICATE_MAPPING",
        "A mapping with this name already exists.",
    ),
    "uq_pipelines_lower_name": (
        "DUPLICATE_PIPELINE",
        "A pipeline with this name already exists.",
    ),
    "uq_sync_runs_active_per_pipeline": (
        "PIPELINE_RUN_ALREADY_ACTIVE",
        "An active execution run is already in progress for this pipeline.",
    ),
    "uq_sync_checkpoints_run_seq": (
        "DUPLICATE_CHECKPOINT",
        "A checkpoint already exists for this sync run and batch sequence.",
    ),
    "uq_sync_checkpoints_run_idem": (
        "DUPLICATE_CHECKPOINT",
        "A checkpoint with this idempotency identity already exists for this sync run.",
    ),
    "uq_mapping_rules_destination": (
        "DUPLICATE_DESTINATION_FIELD",
        "Duplicate mapping rule for destination field.",
    ),
    "uq_mapping_rules_ordinal": (
        "INVALID_MAPPING_RULE",
        "Duplicate ordinal position in mapping rules.",
    ),
    "uq_schema_objects_schema_object_key": (
        "INVALID_CONFIGURATION",
        "Duplicate object key in discovered schema snapshot.",
    ),
    "uq_schema_fields_object_path": (
        "INVALID_CONFIGURATION",
        "Duplicate field path in schema object.",
    ),
    "uq_pipeline_schedules_pipeline": (
        "SCHEDULE_ALREADY_EXISTS",
        "A recurring schedule already exists for this pipeline.",
    ),
    "uq_sched_jobs_occurrence_key": (
        "DUPLICATE_SCHEDULE_OCCURRENCE",
        "A scheduled execution job already exists for this occurrence.",
    ),
    "uq_sched_jobs_sched_occ": (
        "DUPLICATE_SCHEDULE_OCCURRENCE",
        "A scheduled execution job already exists for this schedule occurrence.",
    ),
    "uq_sync_runs_scheduled_job_id": (
        "DUPLICATE_SCHEDULE_DISPATCH",
        "A sync execution run is already linked to this scheduled job.",
    ),
    "discovered_schemas_connection_id_key": (
        "INVALID_CONFIGURATION",
        "A discovered schema snapshot already exists for this connection.",
    ),
    "uq_users_normalized_email": (
        "DUPLICATE_USER_EMAIL",
        "A user account with this email address already exists.",
    ),
    "uq_auth_sessions_token_digest": (
        "SESSION_CONFLICT",
        "Session token conflict detected.",
    ),
}

_CONNECTION_IN_USE_CONSTRAINTS = frozenset(
    {
        "mappings_source_connection_id_fkey",
        "mappings_destination_connection_id_fkey",
        "pipelines_source_connection_id_fkey",
        "pipelines_destination_connection_id_fkey",
    }
)

_MAPPING_IN_USE_CONSTRAINTS = frozenset(
    {
        "pipelines_mapping_id_fkey",
    }
)


def _extract_constraint_name(exc: psycopg.Error) -> str | None:
    diag = getattr(exc, "diag", None)
    raw = getattr(diag, "constraint_name", None) if diag is not None else None
    return str(raw) if raw else None


def translate_db_error(exc: Exception) -> DatabaseError:
    """Translate psycopg driver errors into safe application database errors."""
    if isinstance(exc, DatabaseError):
        return exc
    if isinstance(exc, (psycopg_pool.PoolTimeout, TimeoutError, psycopg.errors.QueryCanceled)):
        return DatabaseTimeoutError("Database operation timed out.")
    if isinstance(exc, psycopg.errors.UniqueViolation):
        constraint = _extract_constraint_name(exc)
        if constraint and constraint in _UNIQUE_CONSTRAINT_MESSAGES:
            error_code, message = _UNIQUE_CONSTRAINT_MESSAGES[constraint]
            return DatabaseConflictError(message, error_code=error_code)
        return DatabaseConflictError(
            "A connection or record with these unique values already exists."
        )
    if isinstance(exc, (psycopg.errors.ForeignKeyViolation, psycopg.errors.RestrictViolation)):
        constraint = _extract_constraint_name(exc)
        if constraint in _CONNECTION_IN_USE_CONSTRAINTS:
            return DatabaseConflictError(
                "Connection is referenced by one or more saved mappings or pipelines and cannot "
                "be deleted.",
                error_code="CONNECTION_IN_USE",
            )
        if constraint in _MAPPING_IN_USE_CONSTRAINTS:
            return DatabaseConflictError(
                "Mapping is referenced by one or more saved pipelines and cannot be deleted.",
                error_code="MAPPING_IN_USE",
            )
        return DatabaseConflictError(
            "Database integrity constraint violated.",
            error_code="INVALID_CONFIGURATION",
        )
    if isinstance(exc, (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)):
        return DatabaseConstraintError("Database validation constraint violated.")
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        return DatabaseUnavailableError("PostgreSQL database is unavailable.")
    if isinstance(exc, psycopg.Error):
        return DatabaseError("Database operation failed.")
    return DatabaseError("Unexpected database error occurred.")


def escape_like_pattern(query_text: str) -> str:
    """Escape SQL LIKE/ILIKE wildcards consistently across parameterized searches."""
    return query_text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BaseRepository:
    """Base repository providing pooled connections, transactions, and safe error translation."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self._db = db_manager

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        """Acquire a pooled connection with consistent error translation."""
        try:
            async with self._db.connection() as conn:
                yield conn
        except DatabaseError:
            raise
        except (psycopg.Error, psycopg_pool.PoolTimeout, TimeoutError) as exc:
            raise translate_db_error(exc) from exc

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        """Acquire a pooled connection inside an explicit atomic psycopg transaction."""
        try:
            async with self._db.connection() as conn:
                async with conn.transaction():
                    yield conn
        except DatabaseError:
            raise
        except (psycopg.Error, psycopg_pool.PoolTimeout, TimeoutError) as exc:
            raise translate_db_error(exc) from exc
