"""Asynchronous PostgreSQL repository for durable sync_execution_logs and retention."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.errors import DatabaseError
from app.repositories.base import BaseRepository, escape_like_pattern, translate_db_error
from app.schemas.monitoring import (
    ExecutionLogPhase,
    ExecutionLogSeverity,
    SyncExecutionLogResponse,
)

_LOG_COLS = """
    id, run_id, pipeline_id, sequence_no, severity, event_code,
    phase, message, context, event_at, created_at
"""

_INSERT_LOG_SQL = """
    INSERT INTO sync_execution_logs (
        id, run_id, pipeline_id, sequence_no, severity,
        event_code, phase, message, context, event_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (run_id, sequence_no) DO NOTHING
"""

_MAX_SEQ_SQL = """
    SELECT COALESCE(MAX(sequence_no), 0)
    FROM sync_execution_logs
    WHERE run_id = %s
"""

_COUNT_ELIGIBLE_RETENTION_SQL = """
    SELECT COUNT(*)
    FROM sync_execution_logs l
    JOIN sync_runs r ON r.id = l.run_id
    WHERE l.event_at < %s
      AND r.status NOT IN (
          'pending', 'running', 'retrying', 'recovering', 'intervention_required'
      )
"""

_COUNT_PROTECTED_ACTIVE_SQL = """
    SELECT COUNT(DISTINCT l.run_id)
    FROM sync_execution_logs l
    JOIN sync_runs r ON r.id = l.run_id
    WHERE l.event_at < %s
      AND r.status IN (
          'pending', 'running', 'retrying', 'recovering', 'intervention_required'
      )
"""

_DELETE_RETENTION_BATCH_SQL = """
    WITH victims AS (
        SELECT l.id
        FROM sync_execution_logs l
        JOIN sync_runs r ON r.id = l.run_id
        WHERE l.event_at < %s
          AND r.status NOT IN (
              'pending', 'running', 'retrying', 'recovering', 'intervention_required'
          )
        ORDER BY l.event_at ASC, l.id ASC
        LIMIT %s
    )
    DELETE FROM sync_execution_logs
    WHERE id IN (SELECT id FROM victims)
"""


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _row_to_log(row: tuple[Any, ...]) -> SyncExecutionLogResponse:
    return SyncExecutionLogResponse(
        id=UUID(str(row[0])),
        runId=UUID(str(row[1])),
        pipelineId=UUID(str(row[2])),
        sequenceNo=int(row[3]),
        severity=cast(ExecutionLogSeverity, str(row[4])),
        eventCode=str(row[5]),
        phase=cast(ExecutionLogPhase | None, str(row[6]) if row[6] is not None else None),
        message=str(row[7]),
        context=dict(row[8]) if isinstance(row[8], dict) else {},
        eventAt=_as_utc(row[9]),
        createdAt=_as_utc(row[10]),
    )


class SyncExecutionLogRepository(BaseRepository):
    """Repository persisting bounded, chronological structured execution logs."""

    async def get_max_sequence(
        self,
        run_id: str,
        *,
        conn: Any | None = None,
    ) -> int:
        """Return the highest persisted log sequence_no for a run (0 if none)."""

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(_MAX_SEQ_SQL, (run_id,))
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

    async def append_logs(
        self,
        entries: list[dict[str, Any]],
        *,
        conn: Any | None = None,
    ) -> int:
        """Persist a batch of sanitized log entries idempotently using one DB round-trip."""
        if not entries:
            return 0

        params_list = [
            (
                str(entry.get("id") or uuid4()),
                str(entry["run_id"]),
                str(entry["pipeline_id"]),
                int(entry["sequence_no"]),
                str(entry["severity"]),
                str(entry["event_code"]),
                entry.get("phase"),
                str(entry["message"]),
                Jsonb(entry.get("context") or {}),
                entry["event_at"],
            )
            for entry in entries
        ]

        async def _run(active_conn: Any) -> int:
            try:
                async with active_conn.cursor() as cur:
                    await cur.executemany(_INSERT_LOG_SQL, params_list)
                return len(params_list)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def list_by_run(
        self,
        run_id: str,
        *,
        severity: ExecutionLogSeverity | None = None,
        event_code: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        limit: int = 100,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncExecutionLogResponse], int]:
        """Return filtered, paginated execution logs ordered chronologically."""
        where_clauses = ["run_id = %s"]
        params: list[Any] = [run_id]

        if severity is not None:
            where_clauses.append("severity = %s")
            params.append(severity)
        if event_code is not None and event_code.strip():
            where_clauses.append("event_code = %s")
            params.append(event_code.strip())
        if start_at is not None:
            where_clauses.append("event_at >= %s")
            params.append(start_at)
        if end_at is not None:
            where_clauses.append("event_at <= %s")
            params.append(end_at)
        if search_query is not None and search_query.strip():
            escaped = escape_like_pattern(search_query.strip())
            pattern = f"%{escaped}%"
            where_clauses.append(
                "(message ILIKE %s ESCAPE '\\' OR event_code ILIKE %s ESCAPE '\\')"
            )
            params.extend([pattern, pattern])

        where_sql = " AND ".join(where_clauses)
        count_sql = "SELECT COUNT(*) FROM sync_execution_logs WHERE __WHERE__".replace(
            "__WHERE__", where_sql
        )
        list_sql = (
            (
                "SELECT __COLS__ FROM sync_execution_logs WHERE __WHERE__ "
                "ORDER BY event_at ASC, sequence_no ASC LIMIT %s OFFSET %s"
            )
            .replace("__COLS__", _LOG_COLS)
            .replace("__WHERE__", where_sql)
        )

        async def _run(active_conn: Any) -> tuple[list[SyncExecutionLogResponse], int]:
            try:
                cur_cnt = await active_conn.execute(count_sql, tuple(params))
                cnt_row = await cur_cnt.fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                cur_rows = await active_conn.execute(list_sql, (*params, limit, offset))
                rows = await cur_rows.fetchall()
                return [_row_to_log(r) for r in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def cleanup_expired_logs(
        self,
        *,
        cutoff_timestamp: datetime,
        dry_run: bool = False,
        batch_limit: int = 5000,
        conn: Any | None = None,
    ) -> tuple[int, int, int]:
        """Safely count and optionally prune logs older than cutoff, never touching active runs."""

        async def _run(active_conn: Any) -> tuple[int, int, int]:
            try:
                cur_el = await active_conn.execute(
                    _COUNT_ELIGIBLE_RETENTION_SQL, (cutoff_timestamp,)
                )
                row_el = await cur_el.fetchone()
                eligible = int(row_el[0]) if row_el else 0

                cur_prot = await active_conn.execute(
                    _COUNT_PROTECTED_ACTIVE_SQL, (cutoff_timestamp,)
                )
                row_prot = await cur_prot.fetchone()
                protected_runs = int(row_prot[0]) if row_prot else 0

                deleted = 0
                if not dry_run and eligible > 0:
                    cur_del = await active_conn.execute(
                        _DELETE_RETENTION_BATCH_SQL,
                        (cutoff_timestamp, max(1, batch_limit)),
                    )
                    deleted = int(cur_del.rowcount or 0)
                return eligible, deleted, protected_runs
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        if dry_run:
            async with self.connection() as pooled_conn:
                return await _run(pooled_conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)
