"""Asynchronous PostgreSQL repository for durable incremental pipeline cursor states."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.base import BaseRepository, translate_db_error
from app.schemas.pipelines import IncrementalCursorStrategy

_SELECT_BY_PIPELINE_SQL = """
    SELECT
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
    FROM pipeline_cursor_states
    WHERE pipeline_id = %s
"""

_SELECT_BY_PIPELINE_FOR_UPDATE_SQL = """
    SELECT
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
    FROM pipeline_cursor_states
    WHERE pipeline_id = %s
    FOR UPDATE
"""

_SELECT_BY_PIPELINE_IDS_SQL = """
    SELECT
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
    FROM pipeline_cursor_states
    WHERE pipeline_id = ANY(%s)
"""

_INSERT_COMMIT_SQL = """
    INSERT INTO pipeline_cursor_states (
        pipeline_id,
        cursor_field_path,
        cursor_strategy,
        cursor_canonical_type,
        last_committed_cursor,
        cursor_config_fingerprint,
        pipeline_version,
        state_version,
        last_run_id,
        reset_count,
        last_reset_at,
        last_committed_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, 0, NULL, NOW())
    RETURNING
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
"""

_UPDATE_COMMIT_SQL = """
    UPDATE pipeline_cursor_states
    SET
        cursor_field_path = %s,
        cursor_strategy = %s,
        cursor_canonical_type = %s,
        last_committed_cursor = %s,
        cursor_config_fingerprint = %s,
        pipeline_version = %s,
        state_version = state_version + 1,
        last_run_id = %s,
        last_committed_at = NOW(),
        updated_at = NOW()
    WHERE pipeline_id = %s
      AND state_version = %s
    RETURNING
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
"""

_RESET_CURSOR_SQL = """
    UPDATE pipeline_cursor_states
    SET
        cursor_field_path = %s,
        cursor_strategy = %s,
        cursor_canonical_type = %s,
        last_committed_cursor = NULL,
        cursor_config_fingerprint = %s,
        pipeline_version = %s,
        state_version = state_version + 1,
        last_run_id = NULL,
        reset_count = reset_count + 1,
        last_reset_at = NOW(),
        updated_at = NOW()
    WHERE pipeline_id = %s
    RETURNING
        pipeline_id, cursor_field_path, cursor_strategy, cursor_canonical_type,
        last_committed_cursor, cursor_config_fingerprint, pipeline_version,
        state_version, last_run_id, reset_count, last_reset_at,
        last_committed_at, created_at, updated_at
"""


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


@dataclass(frozen=True)
class PipelineCursorRecord:
    """Database domain representation of one pipeline's incremental cursor state."""

    pipeline_id: str
    cursor_field_path: str
    cursor_strategy: IncrementalCursorStrategy
    cursor_canonical_type: str
    last_committed_cursor: str | None
    cursor_config_fingerprint: str
    pipeline_version: int
    state_version: int
    last_run_id: str | None
    reset_count: int
    last_reset_at: datetime | None
    last_committed_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _row_to_record(row: tuple[Any, ...]) -> PipelineCursorRecord:
    return PipelineCursorRecord(
        pipeline_id=str(row[0]),
        cursor_field_path=str(row[1]),
        cursor_strategy=cast(IncrementalCursorStrategy, str(row[2])),
        cursor_canonical_type=str(row[3]),
        last_committed_cursor=str(row[4]) if row[4] is not None else None,
        cursor_config_fingerprint=str(row[5]),
        pipeline_version=int(row[6]),
        state_version=int(row[7]),
        last_run_id=str(row[8]) if row[8] is not None else None,
        reset_count=int(row[9]),
        last_reset_at=_as_utc(row[10]) if row[10] is not None else None,
        last_committed_at=_as_utc(row[11]) if row[11] is not None else None,
        created_at=_as_utc(row[12]),
        updated_at=_as_utc(row[13]),
    )


class PipelineCursorRepository(BaseRepository):
    """Repository persisting per-pipeline incremental cursor progress with version locks."""

    async def get_by_pipeline_id(
        self,
        pipeline_id: str,
        *,
        for_update: bool = False,
        conn: Any | None = None,
    ) -> PipelineCursorRecord | None:
        """Fetch cursor state for one pipeline, or None if never initialized."""
        sql_stmt = _SELECT_BY_PIPELINE_FOR_UPDATE_SQL if for_update else _SELECT_BY_PIPELINE_SQL

        async def _run(active_conn: Any) -> PipelineCursorRecord | None:
            try:
                cur = await active_conn.execute(sql_stmt, (pipeline_id,))
                row = await cur.fetchone()
                return _row_to_record(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_by_pipeline_ids(
        self,
        pipeline_ids: list[str],
        *,
        conn: Any | None = None,
    ) -> dict[str, PipelineCursorRecord]:
        """Batch fetch cursor states for pipeline enrichment."""
        if not pipeline_ids:
            return {}

        uuid_vals = [UUID(pid) for pid in pipeline_ids]

        async def _run(active_conn: Any) -> dict[str, PipelineCursorRecord]:
            try:
                cur = await active_conn.execute(_SELECT_BY_PIPELINE_IDS_SQL, (uuid_vals,))
                rows = await cur.fetchall()
                records = [_row_to_record(row) for row in rows]
                return {rec.pipeline_id: rec for rec in records}
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def commit_cursor(
        self,
        *,
        pipeline_id: str,
        cursor_field_path: str,
        cursor_strategy: IncrementalCursorStrategy,
        cursor_canonical_type: str,
        last_committed_cursor: str,
        cursor_config_fingerprint: str,
        pipeline_version: int,
        run_id: str,
        expected_state_version: int | None = None,
        conn: Any | None = None,
    ) -> PipelineCursorRecord:
        """Persist or advance committed cursor atomically while blocking stale writers."""

        async def _run(active_conn: Any) -> PipelineCursorRecord:
            try:
                existing = await self.get_by_pipeline_id(
                    pipeline_id,
                    for_update=True,
                    conn=active_conn,
                )
                if existing is None:
                    if expected_state_version is not None:
                        raise DatabaseConflictError(
                            "Cursor state changed unexpectedly before commit.",
                            error_code="STALE_CURSOR_ADVANCEMENT",
                        )
                    cur = await active_conn.execute(
                        _INSERT_COMMIT_SQL,
                        (
                            pipeline_id,
                            cursor_field_path,
                            cursor_strategy,
                            cursor_canonical_type,
                            last_committed_cursor,
                            cursor_config_fingerprint,
                            pipeline_version,
                            run_id,
                        ),
                    )
                    row = await cur.fetchone()
                    if row is None:
                        raise DatabaseError("Expected inserted pipeline cursor record.")
                    return _row_to_record(row)

                target_version = (
                    expected_state_version
                    if expected_state_version is not None
                    else existing.state_version
                )
                if existing.state_version != target_version:
                    raise DatabaseConflictError(
                        "Cursor state advanced concurrently; refusing stale overwrite.",
                        error_code="STALE_CURSOR_ADVANCEMENT",
                    )
                if (
                    existing.last_committed_cursor is not None
                    and existing.cursor_config_fingerprint != cursor_config_fingerprint
                ):
                    raise DatabaseConflictError(
                        "Pipeline cursor configuration changed; refusing stale advancement.",
                        error_code="CURSOR_CONFIGURATION_MISMATCH",
                    )
                cur = await active_conn.execute(
                    _UPDATE_COMMIT_SQL,
                    (
                        cursor_field_path,
                        cursor_strategy,
                        cursor_canonical_type,
                        last_committed_cursor,
                        cursor_config_fingerprint,
                        pipeline_version,
                        run_id,
                        pipeline_id,
                        target_version,
                    ),
                )
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseConflictError(
                        "Cursor state version mismatch during commit.",
                        error_code="STALE_CURSOR_ADVANCEMENT",
                    )
                return _row_to_record(row)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def reset_cursor(
        self,
        *,
        pipeline_id: str,
        cursor_field_path: str,
        cursor_strategy: IncrementalCursorStrategy,
        cursor_canonical_type: str,
        cursor_config_fingerprint: str,
        pipeline_version: int,
        conn: Any | None = None,
    ) -> PipelineCursorRecord | None:
        """Clear committed cursor value while incrementing reset audit counter."""

        async def _run(active_conn: Any) -> PipelineCursorRecord | None:
            try:
                cur = await active_conn.execute(
                    _RESET_CURSOR_SQL,
                    (
                        cursor_field_path,
                        cursor_strategy,
                        cursor_canonical_type,
                        cursor_config_fingerprint,
                        pipeline_version,
                        pipeline_id,
                    ),
                )
                row = await cur.fetchone()
                return _row_to_record(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)
