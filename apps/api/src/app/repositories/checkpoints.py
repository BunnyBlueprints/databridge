"""Asynchronous PostgreSQL repository for durable batch execution checkpoints."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.base import BaseRepository, translate_db_error
from app.schemas.sync_runs import (
    CheckpointState,
    SyncCheckpointResponse,
    SyncCheckpointStateCounts,
    WriteOutcome,
)

_CHECKPOINT_COLUMNS = """
    id, run_id, pipeline_id, sequence_no, idempotency_key,
    checkpoint_state, source_boundary, snapshot_fingerprint,
    rows_extracted, rows_transformed, rows_inserted,
    rows_updated, rows_skipped, rows_failed,
    write_outcome, idempotency_strategy, retry_count,
    error_code, error_message, recovery_metadata,
    committed_at, created_at, updated_at
"""

_INSERT_CHECKPOINT_SQL = """
    INSERT INTO sync_checkpoints (
        id, run_id, pipeline_id, sequence_no, idempotency_key,
        checkpoint_state, source_boundary, snapshot_fingerprint,
        rows_extracted, rows_transformed, write_outcome, idempotency_strategy,
        recovery_metadata
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING __COLS__
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_REOPEN_CHECKPOINT_SQL = """
    UPDATE sync_checkpoints
    SET
        checkpoint_state = 'processing',
        write_outcome = 'in_flight',
        retry_count = retry_count + 1,
        rows_extracted = %s,
        rows_transformed = %s,
        error_code = NULL,
        error_message = NULL,
        recovery_metadata = %s,
        updated_at = NOW()
    WHERE id = %s
      AND checkpoint_state IN ('pending', 'retry_pending', 'ambiguous')
    RETURNING __COLS__
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_MARK_COMMITTED_SQL = """
    UPDATE sync_checkpoints
    SET
        checkpoint_state = 'committed',
        write_outcome = 'committed',
        rows_inserted = %s,
        rows_updated = %s,
        rows_skipped = %s,
        error_code = NULL,
        error_message = NULL,
        recovery_metadata = COALESCE(recovery_metadata, '{}'::jsonb) || %s,
        committed_at = COALESCE(committed_at, NOW()),
        updated_at = NOW()
    WHERE id = %s
      AND checkpoint_state IN ('processing', 'pending')
    RETURNING __COLS__
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_MARK_STATE_SQL = """
    UPDATE sync_checkpoints
    SET
        checkpoint_state = %s,
        write_outcome = %s,
        rows_failed = %s,
        error_code = %s,
        error_message = %s,
        recovery_metadata = COALESCE(recovery_metadata, '{}'::jsonb) || %s,
        updated_at = NOW()
    WHERE id = %s
      AND checkpoint_state <> 'committed'
    RETURNING __COLS__
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_PROMOTE_PROCESSING_TO_AMBIGUOUS_SQL = """
    UPDATE sync_checkpoints
    SET
        checkpoint_state = 'ambiguous',
        write_outcome = 'ambiguous',
        error_code = COALESCE(error_code, %s),
        error_message = COALESCE(error_message, %s),
        updated_at = NOW()
    WHERE run_id = %s
      AND checkpoint_state = 'processing'
    RETURNING __COLS__
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_COUNT_BY_RUN_SQL = """
    SELECT COUNT(*)
    FROM sync_checkpoints
    WHERE run_id = %s
"""

_LIST_BY_RUN_SQL = """
    SELECT __COLS__
    FROM sync_checkpoints
    WHERE run_id = %s
    ORDER BY sequence_no ASC
    LIMIT %s OFFSET %s
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_SELECT_ALL_BY_RUN_SQL = """
    SELECT __COLS__
    FROM sync_checkpoints
    WHERE run_id = %s
    ORDER BY sequence_no ASC
""".replace("__COLS__", _CHECKPOINT_COLUMNS)

_COUNT_STATES_SQL = """
    SELECT checkpoint_state, COUNT(*)
    FROM sync_checkpoints
    WHERE run_id = %s
    GROUP BY checkpoint_state
"""


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _row_to_checkpoint(row: tuple[Any, ...]) -> SyncCheckpointResponse:
    return SyncCheckpointResponse(
        id=UUID(str(row[0])),
        runId=UUID(str(row[1])),
        pipelineId=UUID(str(row[2])),
        sequenceNo=int(row[3]),
        idempotencyKey=str(row[4]),
        checkpointState=cast(CheckpointState, str(row[5])),
        sourceBoundary=dict(row[6]) if isinstance(row[6], dict) else {},
        snapshotFingerprint=str(row[7]),
        rowsExtracted=int(row[8]),
        rowsTransformed=int(row[9]),
        rowsInserted=int(row[10]),
        rowsUpdated=int(row[11]),
        rowsSkipped=int(row[12]),
        rowsFailed=int(row[13]),
        writeOutcome=cast(WriteOutcome, str(row[14])),
        idempotencyStrategy=str(row[15]),
        retryCount=int(row[16]),
        errorCode=str(row[17]) if row[17] is not None else None,
        errorMessage=str(row[18]) if row[18] is not None else None,
        recoveryMetadata=dict(row[19]) if isinstance(row[19], dict) else {},
        committedAt=_as_utc(row[20]) if row[20] is not None else None,
        createdAt=_as_utc(row[21]),
        updatedAt=_as_utc(row[22]),
    )


class SyncCheckpointRepository(BaseRepository):
    """Repository managing durable sync_checkpoints rows and state transitions."""

    async def insert_checkpoint(
        self,
        *,
        run_id: str,
        pipeline_id: str,
        sequence_no: int,
        idempotency_key: str,
        checkpoint_state: CheckpointState = "processing",
        source_boundary: dict[str, Any],
        snapshot_fingerprint: str,
        rows_extracted: int,
        rows_transformed: int,
        write_outcome: WriteOutcome = "in_flight",
        idempotency_strategy: str,
        recovery_metadata: dict[str, Any] | None = None,
        checkpoint_id: str | None = None,
        expected_claim_id: str | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse:
        """Insert a new unique batch checkpoint (raises DUPLICATE_CHECKPOINT on conflict)."""
        record_id = checkpoint_id or str(uuid4())
        params = (
            record_id,
            run_id,
            pipeline_id,
            sequence_no,
            idempotency_key,
            checkpoint_state,
            Jsonb(source_boundary),
            snapshot_fingerprint,
            rows_extracted,
            rows_transformed,
            write_outcome,
            idempotency_strategy,
            Jsonb(recovery_metadata or {}),
        )

        async def _run(active_conn: Any) -> SyncCheckpointResponse:
            try:
                if expected_claim_id is not None:
                    cur_own = await active_conn.execute(
                        """
                        SELECT id FROM sync_runs
                        WHERE id = %s
                          AND recovery_claim_id = %s::uuid
                          AND (
                              recovery_lease_expires_at IS NULL
                              OR recovery_lease_expires_at >= NOW()
                          )
                        """,
                        (run_id, expected_claim_id),
                    )
                    if await cur_own.fetchone() is None:
                        raise DatabaseConflictError(
                            "Run execution lease expired before checkpoint insert.",
                            error_code="STALE_RECOVERY_CLAIM",
                        )
                cur = await active_conn.execute(_INSERT_CHECKPOINT_SQL, params)
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseError("Expected persisted checkpoint row was not returned.")
                return _row_to_checkpoint(row)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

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
        """Transition a retry_pending/ambiguous checkpoint back to processing for replay."""
        params = (rows_extracted, rows_transformed, Jsonb(recovery_metadata or {}), checkpoint_id)

        async def _run(active_conn: Any) -> SyncCheckpointResponse | None:
            try:
                if expected_claim_id is not None:
                    cur_own = await active_conn.execute(
                        """
                        SELECT c.id FROM sync_checkpoints c
                        JOIN sync_runs r ON r.id = c.run_id
                        WHERE c.id = %s
                          AND r.recovery_claim_id = %s::uuid
                          AND (
                              r.recovery_lease_expires_at IS NULL
                              OR r.recovery_lease_expires_at >= NOW()
                          )
                        """,
                        (checkpoint_id, expected_claim_id),
                    )
                    if await cur_own.fetchone() is None:
                        raise DatabaseConflictError(
                            "Run execution lease expired before checkpoint replay.",
                            error_code="STALE_RECOVERY_CLAIM",
                        )
                cur = await active_conn.execute(_REOPEN_CHECKPOINT_SQL, params)
                row = await cur.fetchone()
                return _row_to_checkpoint(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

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
        """Mark an existing checkpoint committed strictly after destination write succeeds."""
        params = (
            rows_inserted,
            rows_updated,
            rows_skipped,
            Jsonb(recovery_metadata or {}),
            checkpoint_id,
        )

        async def _run(active_conn: Any) -> SyncCheckpointResponse | None:
            try:
                if expected_claim_id is not None:
                    cur_own = await active_conn.execute(
                        """
                        SELECT c.id FROM sync_checkpoints c
                        JOIN sync_runs r ON r.id = c.run_id
                        WHERE c.id = %s
                          AND r.recovery_claim_id = %s::uuid
                          AND (
                              r.recovery_lease_expires_at IS NULL
                              OR r.recovery_lease_expires_at >= NOW()
                          )
                        """,
                        (checkpoint_id, expected_claim_id),
                    )
                    if await cur_own.fetchone() is None:
                        raise DatabaseConflictError(
                            "Run execution lease expired before checkpoint commit.",
                            error_code="STALE_RECOVERY_CLAIM",
                        )
                cur = await active_conn.execute(_MARK_COMMITTED_SQL, params)
                row = await cur.fetchone()
                return _row_to_checkpoint(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def mark_state(
        self,
        checkpoint_id: str,
        *,
        checkpoint_state: CheckpointState,
        write_outcome: WriteOutcome,
        rows_failed: int = 0,
        error_code: str | None = None,
        error_message: str | None = None,
        recovery_metadata: dict[str, Any] | None = None,
        conn: Any | None = None,
    ) -> SyncCheckpointResponse | None:
        """Transition an uncommitted checkpoint to retry_pending, ambiguous, or failed."""
        params = (
            checkpoint_state,
            write_outcome,
            rows_failed,
            error_code,
            error_message,
            Jsonb(recovery_metadata or {}),
            checkpoint_id,
        )

        async def _run(active_conn: Any) -> SyncCheckpointResponse | None:
            try:
                cur = await active_conn.execute(_MARK_STATE_SQL, params)
                row = await cur.fetchone()
                return _row_to_checkpoint(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def promote_processing_to_ambiguous(
        self,
        run_id: str,
        *,
        error_code: str = "AMBIGUOUS_WRITE_OUTCOME",
        error_message: str = (
            "Execution process was interrupted while batch write was in flight; "
            "destination commit outcome cannot be proven without reconciliation."
        ),
        conn: Any | None = None,
    ) -> list[SyncCheckpointResponse]:
        """Mark any dangling in-flight processing checkpoints for a crashed run as ambiguous."""

        async def _run(active_conn: Any) -> list[SyncCheckpointResponse]:
            try:
                cur = await active_conn.execute(
                    _PROMOTE_PROCESSING_TO_AMBIGUOUS_SQL,
                    (error_code, error_message, run_id),
                )
                rows = await cur.fetchall()
                return [_row_to_checkpoint(r) for r in rows]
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
        limit: int = 200,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncCheckpointResponse], int]:
        """List persisted batch checkpoints for a run ordered by sequence_no ASC."""

        async def _run(active_conn: Any) -> tuple[list[SyncCheckpointResponse], int]:
            try:
                c_cur = await active_conn.execute(_COUNT_BY_RUN_SQL, (run_id,))
                c_row = await c_cur.fetchone()
                total = int(c_row[0]) if c_row is not None else 0

                cur = await active_conn.execute(_LIST_BY_RUN_SQL, (run_id, limit, offset))
                rows = await cur.fetchall()
                return [_row_to_checkpoint(r) for r in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_all_by_run(
        self,
        run_id: str,
        *,
        conn: Any | None = None,
    ) -> list[SyncCheckpointResponse]:
        """Load every checkpoint for a sync run ordered deterministically by sequence_no ASC."""

        async def _run(active_conn: Any) -> list[SyncCheckpointResponse]:
            try:
                cur = await active_conn.execute(_SELECT_ALL_BY_RUN_SQL, (run_id,))
                rows = await cur.fetchall()
                return [_row_to_checkpoint(r) for r in rows]
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_state_counts(
        self,
        run_id: str,
        *,
        conn: Any | None = None,
    ) -> SyncCheckpointStateCounts:
        """Compute grouped checkpoint counts by durability state."""

        async def _run(active_conn: Any) -> SyncCheckpointStateCounts:
            try:
                cur = await active_conn.execute(_COUNT_STATES_SQL, (run_id,))
                rows = await cur.fetchall()
                counts: dict[str, int] = {str(r[0]): int(r[1]) for r in rows}
                return SyncCheckpointStateCounts(
                    pending=counts.get("pending", 0),
                    processing=counts.get("processing", 0),
                    committed=counts.get("committed", 0),
                    failed=counts.get("failed", 0),
                    retryPending=counts.get("retry_pending", 0),
                    ambiguous=counts.get("ambiguous", 0),
                )
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)
