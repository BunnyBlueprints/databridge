"""Asynchronous PostgreSQL repository for pipeline schedules, jobs, atomic dispatch, and claims."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.errors import DatabaseConflictError, DatabaseError
from app.repositories.base import BaseRepository, escape_like_pattern, translate_db_error
from app.repositories.sync_runs import _RUN_RETURNING_COLS, GLOBAL_ADMISSION_LOCK_KEY, _row_to_run
from app.schemas.pipelines import IncrementalCursorStrategy, PipelineSyncMode, PipelineWriteStrategy
from app.schemas.schedules import (
    IntervalUnit,
    MisfirePolicy,
    OverlapPolicy,
    PipelineScheduleResponse,
    ScheduledExecutionJobResponse,
    ScheduledJobStatus,
    ScheduleType,
    describe_schedule,
    format_occurrence_key,
)
from app.schemas.sync_runs import SyncRunResponse, SyncRunStatus

_SCHEDULE_COLS = """
    s.id, s.pipeline_id, s.schedule_type, s.interval_value, s.interval_unit,
    s.cron_expression, s.timezone, s.is_enabled, s.start_at, s.next_run_at,
    s.last_scheduled_at, s.last_dispatched_at, s.last_job_id, s.last_run_id,
    s.last_job_status, s.overlap_policy, s.misfire_policy,
    s.missed_occurrence_count, s.skipped_occurrence_count, s.schedule_version,
    s.created_at, s.updated_at,
    p.name AS pipeline_name, p.status AS pipeline_status, p.is_enabled AS pipeline_is_enabled,
    r.status AS last_run_status,
    s.created_by_user_id, s.updated_by_user_id, u_upd.email AS updated_by_email
"""

_JOB_COLS = """
    j.id, j.schedule_id, j.pipeline_id, j.schedule_version, j.scheduled_for,
    j.occurrence_key, j.job_status, j.sync_run_id, j.claim_id, j.claim_expires_at,
    j.attempt_count, j.reason_code, j.reason_message, j.metadata,
    j.dispatched_at, j.completed_at, j.created_at, j.updated_at,
    p.name AS pipeline_name,
    r.status AS sync_run_status
"""

_RAW_JOB_RET_COLS = """
    id, schedule_id, pipeline_id, schedule_version, scheduled_for,
    occurrence_key, job_status, sync_run_id, claim_id, claim_expires_at,
    attempt_count, reason_code, reason_message, metadata,
    dispatched_at, completed_at, created_at, updated_at
"""


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _row_to_schedule(row: tuple[Any, ...]) -> PipelineScheduleResponse:
    sched_type = cast(ScheduleType, str(row[2]))
    interval_val = int(row[3]) if row[3] is not None else None
    interval_unit = cast(IntervalUnit | None, str(row[4]) if row[4] is not None else None)
    cron_expr = str(row[5]) if row[5] is not None else None
    tz_name = str(row[6])
    return PipelineScheduleResponse(
        id=UUID(str(row[0])),
        pipelineId=UUID(str(row[1])),
        pipelineName=str(row[22]) if len(row) > 22 and row[22] is not None else None,
        pipelineStatus=str(row[23]) if len(row) > 23 and row[23] is not None else None,
        pipelineIsEnabled=bool(row[24]) if len(row) > 24 and row[24] is not None else None,
        scheduleType=sched_type,
        intervalValue=interval_val,
        intervalUnit=interval_unit,
        cronExpression=cron_expr,
        timezone=tz_name,
        isEnabled=bool(row[7]),
        startAt=_as_utc(row[8]) if row[8] is not None else None,
        nextRunAt=_as_utc(row[9]) if row[9] is not None else None,
        lastScheduledAt=_as_utc(row[10]) if row[10] is not None else None,
        lastDispatchedAt=_as_utc(row[11]) if row[11] is not None else None,
        lastJobId=UUID(str(row[12])) if row[12] is not None else None,
        lastRunId=UUID(str(row[13])) if row[13] is not None else None,
        lastJobStatus=cast(
            ScheduledJobStatus | None, str(row[14]) if row[14] is not None else None
        ),
        lastRunStatus=cast(
            SyncRunStatus | None,
            str(row[25]) if len(row) > 25 and row[25] is not None else None,
        ),
        overlapPolicy=cast(OverlapPolicy, str(row[15])),
        misfirePolicy=cast(MisfirePolicy, str(row[16])),
        missedOccurrenceCount=int(row[17] or 0),
        skippedOccurrenceCount=int(row[18] or 0),
        scheduleVersion=int(row[19]),
        description=describe_schedule(
            schedule_type=sched_type,
            interval_value=interval_val,
            interval_unit=interval_unit,
            cron_expression=cron_expr,
            timezone_name=tz_name,
        ),
        createdByUserId=UUID(str(row[26])) if len(row) > 26 and row[26] is not None else None,
        updatedByUserId=UUID(str(row[27])) if len(row) > 27 and row[27] is not None else None,
        updatedByEmail=str(row[28]) if len(row) > 28 and row[28] is not None else None,
        createdAt=_as_utc(row[20]),
        updatedAt=_as_utc(row[21]),
    )


def _row_to_job(row: tuple[Any, ...]) -> ScheduledExecutionJobResponse:
    return ScheduledExecutionJobResponse(
        id=UUID(str(row[0])),
        scheduleId=UUID(str(row[1])) if row[1] is not None else None,
        pipelineId=UUID(str(row[2])),
        pipelineName=str(row[18]) if len(row) > 18 and row[18] is not None else None,
        scheduleVersion=int(row[3]),
        scheduledFor=_as_utc(row[4]),
        occurrenceKey=str(row[5]),
        jobStatus=cast(ScheduledJobStatus, str(row[6])),
        syncRunId=UUID(str(row[7])) if row[7] is not None else None,
        syncRunStatus=cast(
            SyncRunStatus | None,
            str(row[19]) if len(row) > 19 and row[19] is not None else None,
        ),
        attemptCount=int(row[10] or 0),
        reasonCode=str(row[11]) if row[11] is not None else None,
        reasonMessage=str(row[12]) if row[12] is not None else None,
        metadata=dict(row[13]) if isinstance(row[13], dict) else {},
        dispatchedAt=_as_utc(row[14]) if row[14] is not None else None,
        completedAt=_as_utc(row[15]) if row[15] is not None else None,
        createdAt=_as_utc(row[16]),
        updatedAt=_as_utc(row[17]),
    )


class ScheduleRepository(BaseRepository):
    """Repository coordinating schedules, occurrence deduplication, and atomic job dispatch."""

    async def get_by_pipeline_id(
        self, pipeline_id: str, *, conn: Any | None = None
    ) -> PipelineScheduleResponse | None:
        """Fetch one pipeline's recurring schedule joined with pipeline and last run metadata."""
        sql_stmt = """
            SELECT __COLS__
            FROM pipeline_schedules s
            JOIN pipelines p ON p.id = s.pipeline_id
            LEFT JOIN sync_runs r ON r.id = s.last_run_id
            LEFT JOIN users u_upd ON u_upd.id = s.updated_by_user_id
            WHERE s.pipeline_id = %s
        """.replace("__COLS__", _SCHEDULE_COLS)

        async def _run(active_conn: Any) -> PipelineScheduleResponse | None:
            try:
                cur = await active_conn.execute(sql_stmt, (pipeline_id,))
                row = await cur.fetchone()
                return _row_to_schedule(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_by_id(
        self, schedule_id: str, *, conn: Any | None = None
    ) -> PipelineScheduleResponse | None:
        """Fetch one schedule by schedule UUID."""
        sql_stmt = """
            SELECT __COLS__
            FROM pipeline_schedules s
            JOIN pipelines p ON p.id = s.pipeline_id
            LEFT JOIN sync_runs r ON r.id = s.last_run_id
            LEFT JOIN users u_upd ON u_upd.id = s.updated_by_user_id
            WHERE s.id = %s
        """.replace("__COLS__", _SCHEDULE_COLS)

        async def _run(active_conn: Any) -> PipelineScheduleResponse | None:
            try:
                cur = await active_conn.execute(sql_stmt, (schedule_id,))
                row = await cur.fetchone()
                return _row_to_schedule(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def create_schedule(
        self,
        *,
        pipeline_id: str,
        schedule_type: ScheduleType,
        interval_value: int | None,
        interval_unit: IntervalUnit | None,
        cron_expression: str | None,
        timezone_name: str,
        is_enabled: bool,
        start_at: datetime | None,
        next_run_at: datetime | None,
        overlap_policy: OverlapPolicy,
        misfire_policy: MisfirePolicy,
        actor_user_id: str | None = None,
        conn: Any | None = None,
    ) -> PipelineScheduleResponse:
        """Insert a recurring schedule for a pipeline."""
        schedule_id = str(uuid4())
        insert_sql = """
            INSERT INTO pipeline_schedules (
                id, pipeline_id, schedule_type, interval_value, interval_unit,
                cron_expression, timezone, is_enabled, start_at, next_run_at,
                overlap_policy, misfire_policy, created_by_user_id, updated_by_user_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::uuid, %s::uuid)
        """
        params = (
            schedule_id,
            pipeline_id,
            schedule_type,
            interval_value,
            interval_unit,
            cron_expression,
            timezone_name,
            is_enabled,
            start_at,
            next_run_at,
            overlap_policy,
            misfire_policy,
            actor_user_id,
            actor_user_id,
        )

        async def _run(active_conn: Any) -> PipelineScheduleResponse:
            try:
                await active_conn.execute(insert_sql, params)
                created = await self.get_by_id(schedule_id, conn=active_conn)
                if created is None:
                    raise DatabaseError("Expected created schedule record was not found.")
                return created
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def update_schedule(
        self,
        pipeline_id: str,
        *,
        schedule_type: ScheduleType,
        interval_value: int | None,
        interval_unit: IntervalUnit | None,
        cron_expression: str | None,
        timezone_name: str,
        is_enabled: bool,
        start_at: datetime | None,
        next_run_at: datetime | None,
        overlap_policy: OverlapPolicy,
        misfire_policy: MisfirePolicy,
        expected_version: int | None = None,
        actor_user_id: str | None = None,
        conn: Any | None = None,
    ) -> PipelineScheduleResponse | None:
        """Update schedule configuration atomically with optimistic concurrency enforcement."""
        check_sql = (
            "SELECT id, schedule_version FROM pipeline_schedules WHERE pipeline_id = %s FOR UPDATE"
        )
        update_sql = """
            UPDATE pipeline_schedules
            SET
                schedule_type = %s,
                interval_value = %s,
                interval_unit = %s,
                cron_expression = %s,
                timezone = %s,
                is_enabled = %s,
                start_at = %s,
                next_run_at = %s,
                overlap_policy = %s,
                misfire_policy = %s,
                updated_by_user_id = COALESCE(%s::uuid, updated_by_user_id),
                schedule_version = schedule_version + 1,
                updated_at = NOW()
            WHERE pipeline_id = %s
              AND (%s::integer IS NULL OR schedule_version = %s::integer)
            RETURNING id
        """

        async def _run(active_conn: Any) -> PipelineScheduleResponse | None:
            try:
                cur_chk = await active_conn.execute(check_sql, (pipeline_id,))
                row_chk = await cur_chk.fetchone()
                if row_chk is None:
                    return None
                cur_ver = int(row_chk[1])
                if expected_version is not None and expected_version != cur_ver:
                    raise DatabaseConflictError(
                        "Schedule version mismatch; reload the latest schedule before editing.",
                        error_code="SCHEDULE_VERSION_CONFLICT",
                    )
                cur_upd = await active_conn.execute(
                    update_sql,
                    (
                        schedule_type,
                        interval_value,
                        interval_unit,
                        cron_expression,
                        timezone_name,
                        is_enabled,
                        start_at,
                        next_run_at,
                        overlap_policy,
                        misfire_policy,
                        actor_user_id,
                        pipeline_id,
                        expected_version,
                        expected_version,
                    ),
                )
                row_upd = await cur_upd.fetchone()
                if row_upd is None:
                    raise DatabaseConflictError(
                        "Schedule changed concurrently; reload and retry.",
                        error_code="SCHEDULE_VERSION_CONFLICT",
                    )
                # Cancel unstarted pending jobs from prior version without touching dispatched runs.
                await active_conn.execute(
                    """
                    UPDATE scheduled_execution_jobs
                    SET
                        job_status = 'cancelled',
                        reason_code = 'SCHEDULE_UPDATED',
                        reason_message = 'Schedule configuration changed before dispatch.',
                        completed_at = NOW(),
                        updated_at = NOW()
                    WHERE schedule_id = %s
                      AND job_status = 'pending'
                    """,
                    (str(row_upd[0]),),
                )
                return await self.get_by_id(str(row_upd[0]), conn=active_conn)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def set_enabled(
        self,
        pipeline_id: str,
        *,
        enabled: bool,
        next_run_at: datetime | None,
        expected_version: int | None = None,
        actor_user_id: str | None = None,
        conn: Any | None = None,
    ) -> PipelineScheduleResponse | None:
        """Enable or disable a pipeline schedule cleanly with version increment."""
        check_sql = (
            "SELECT id, schedule_version FROM pipeline_schedules WHERE pipeline_id = %s FOR UPDATE"
        )
        upd_sql = """
            UPDATE pipeline_schedules
            SET
                is_enabled = %s,
                next_run_at = %s,
                updated_by_user_id = COALESCE(%s::uuid, updated_by_user_id),
                schedule_version = schedule_version + 1,
                updated_at = NOW()
            WHERE pipeline_id = %s
              AND (%s::integer IS NULL OR schedule_version = %s::integer)
            RETURNING id
        """

        async def _run(active_conn: Any) -> PipelineScheduleResponse | None:
            try:
                cur_chk = await active_conn.execute(check_sql, (pipeline_id,))
                row_chk = await cur_chk.fetchone()
                if row_chk is None:
                    return None
                if expected_version is not None and expected_version != int(row_chk[1]):
                    raise DatabaseConflictError(
                        "Schedule version mismatch; reload the latest schedule.",
                        error_code="SCHEDULE_VERSION_CONFLICT",
                    )
                cur_upd = await active_conn.execute(
                    upd_sql,
                    (
                        enabled,
                        next_run_at,
                        actor_user_id,
                        pipeline_id,
                        expected_version,
                        expected_version,
                    ),
                )
                row_upd = await cur_upd.fetchone()
                if row_upd is None:
                    raise DatabaseConflictError(
                        "Schedule changed concurrently; reload and retry.",
                        error_code="SCHEDULE_VERSION_CONFLICT",
                    )
                if not enabled:
                    await active_conn.execute(
                        """
                        UPDATE scheduled_execution_jobs
                        SET
                            job_status = 'cancelled',
                            reason_code = 'SCHEDULE_DISABLED',
                            reason_message = 'Schedule was disabled before dispatch.',
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE schedule_id = %s
                          AND job_status = 'pending'
                        """,
                        (str(row_upd[0]),),
                    )
                return await self.get_by_id(str(row_upd[0]), conn=active_conn)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def delete_schedule(self, pipeline_id: str, *, conn: Any | None = None) -> UUID | None:
        """Delete the active schedule while preserving historical jobs & sync runs."""
        select_sql = "SELECT id FROM pipeline_schedules WHERE pipeline_id = %s FOR UPDATE"
        cancel_pending_sql = """
            UPDATE scheduled_execution_jobs
            SET
                job_status = 'cancelled',
                reason_code = 'SCHEDULE_DELETED',
                reason_message = 'Cancelled because pipeline schedule was deleted before dispatch.',
                completed_at = NOW(),
                updated_at = NOW()
            WHERE schedule_id = %s
              AND job_status = 'pending'
        """
        delete_sql = "DELETE FROM pipeline_schedules WHERE id = %s RETURNING id"

        async def _run(active_conn: Any) -> UUID | None:
            try:
                cur_s = await active_conn.execute(select_sql, (pipeline_id,))
                row_s = await cur_s.fetchone()
                if row_s is None:
                    return None
                sid = str(row_s[0])
                await active_conn.execute(cancel_pending_sql, (sid,))
                await active_conn.execute(delete_sql, (sid,))
                return UUID(sid)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def disable_by_pipeline_id(self, pipeline_id: str, *, conn: Any | None = None) -> None:
        """Disable any existing schedule when its pipeline is archived."""
        await self.set_enabled(pipeline_id, enabled=False, next_run_at=None, conn=conn)

    async def list_schedules(
        self,
        *,
        is_enabled: bool | None = None,
        schedule_type: ScheduleType | None = None,
        pipeline_id: str | None = None,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[PipelineScheduleResponse], int]:
        """List global recurring schedules with bounded pagination and safe filters."""
        clauses = ["1 = 1"]
        params: list[Any] = []
        if is_enabled is not None:
            clauses.append("s.is_enabled = %s")
            params.append(is_enabled)
        if schedule_type is not None:
            clauses.append("s.schedule_type = %s")
            params.append(schedule_type)
        if pipeline_id is not None:
            clauses.append("s.pipeline_id = %s")
            params.append(pipeline_id)
        if search_query is not None and search_query.strip():
            escaped = escape_like_pattern(search_query.strip())
            pat = f"%{escaped}%"
            clauses.append(
                "(p.name ILIKE %s ESCAPE '\\' OR s.timezone ILIKE %s ESCAPE '\\' "
                "OR COALESCE(s.cron_expression, '') ILIKE %s ESCAPE '\\')"
            )
            params.extend([pat, pat, pat])

        where_sql = " AND ".join(clauses)
        count_sql = (
            "SELECT COUNT(*) FROM pipeline_schedules s JOIN pipelines p ON p.id = s.pipeline_id "
            "WHERE __WHERE__"
        ).replace("__WHERE__", where_sql)
        list_sql = (
            (
                "SELECT __COLS__ FROM pipeline_schedules s "
                "JOIN pipelines p ON p.id = s.pipeline_id "
                "LEFT JOIN sync_runs r ON r.id = s.last_run_id "
                "LEFT JOIN users u_upd ON u_upd.id = s.updated_by_user_id "
                "WHERE __WHERE__ ORDER BY s.is_enabled DESC, s.next_run_at ASC NULLS LAST, "
                "s.updated_at DESC LIMIT %s OFFSET %s"
            )
            .replace("__COLS__", _SCHEDULE_COLS)
            .replace("__WHERE__", where_sql)
        )

        async def _run(active_conn: Any) -> tuple[list[PipelineScheduleResponse], int]:
            try:
                cur_c = await active_conn.execute(count_sql, tuple(params))
                cnt = await cur_c.fetchone()
                total = int(cnt[0]) if cnt else 0
                cur_r = await active_conn.execute(list_sql, (*params, limit, offset))
                rows = await cur_r.fetchall()
                return [_row_to_schedule(r) for r in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def list_jobs(
        self,
        *,
        pipeline_id: str | None = None,
        schedule_id: str | None = None,
        job_status: ScheduledJobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[ScheduledExecutionJobResponse], int]:
        """List durable scheduled occurrence jobs in reverse chronological order."""
        clauses = ["1 = 1"]
        params: list[Any] = []
        if pipeline_id is not None:
            clauses.append("j.pipeline_id = %s")
            params.append(pipeline_id)
        if schedule_id is not None:
            clauses.append("j.schedule_id = %s")
            params.append(schedule_id)
        if job_status is not None:
            clauses.append("j.job_status = %s")
            params.append(job_status)

        where_sql = " AND ".join(clauses)
        count_sql = "SELECT COUNT(*) FROM scheduled_execution_jobs j WHERE __WHERE__".replace(
            "__WHERE__", where_sql
        )
        list_sql = (
            (
                "SELECT __COLS__ FROM scheduled_execution_jobs j "
                "JOIN pipelines p ON p.id = j.pipeline_id "
                "LEFT JOIN sync_runs r ON r.id = j.sync_run_id "
                "WHERE __WHERE__ ORDER BY j.scheduled_for DESC, j.created_at DESC, j.id DESC "
                "LIMIT %s OFFSET %s"
            )
            .replace("__COLS__", _JOB_COLS)
            .replace("__WHERE__", where_sql)
        )

        async def _run(active_conn: Any) -> tuple[list[ScheduledExecutionJobResponse], int]:
            try:
                cur_c = await active_conn.execute(count_sql, tuple(params))
                cnt = await cur_c.fetchone()
                total = int(cnt[0]) if cnt else 0
                cur_r = await active_conn.execute(list_sql, (*params, limit, offset))
                rows = await cur_r.fetchall()
                return [_row_to_job(r) for r in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def poll_and_materialize_due_schedules(
        self,
        *,
        now_utc: datetime,
        batch_limit: int,
        evaluator: Callable[[PipelineScheduleResponse], Any],
        conn: Any | None = None,
    ) -> list[ScheduledExecutionJobResponse]:
        """Atomically lock due schedules, create deduplicated jobs, and advance next_run_at."""
        select_due_sql = """
            SELECT
                s.id, s.pipeline_id, s.schedule_type, s.interval_value, s.interval_unit,
                s.cron_expression, s.timezone, s.is_enabled, s.start_at, s.next_run_at,
                s.last_scheduled_at, s.last_dispatched_at, s.last_job_id, s.last_run_id,
                s.last_job_status, s.overlap_policy, s.misfire_policy,
                s.missed_occurrence_count, s.skipped_occurrence_count, s.schedule_version,
                s.created_at, s.updated_at,
                p.name, p.status, p.is_enabled, NULL::varchar
            FROM pipeline_schedules s
            JOIN pipelines p ON p.id = s.pipeline_id
            WHERE s.is_enabled = TRUE
              AND s.next_run_at IS NOT NULL
              AND s.next_run_at <= %s
            ORDER BY s.next_run_at ASC
            LIMIT %s
            FOR UPDATE OF s SKIP LOCKED
        """
        insert_job_sql = """
            INSERT INTO scheduled_execution_jobs (
                id, schedule_id, pipeline_id, schedule_version,
                scheduled_for, occurrence_key, job_status, metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)
            ON CONFLICT DO NOTHING
            RETURNING __COLS__
        """.replace("__COLS__", _RAW_JOB_RET_COLS)
        advance_sql = """
            UPDATE pipeline_schedules
            SET
                next_run_at = %s,
                last_scheduled_at = %s,
                missed_occurrence_count = missed_occurrence_count + %s,
                last_job_id = COALESCE(%s, last_job_id),
                updated_at = NOW()
            WHERE id = %s AND schedule_version = %s
        """

        async def _run(active_conn: Any) -> list[ScheduledExecutionJobResponse]:
            try:
                cur_due = await active_conn.execute(select_due_sql, (now_utc, batch_limit))
                due_rows = await cur_due.fetchall()
                created_jobs: list[ScheduledExecutionJobResponse] = []

                for raw in due_rows:
                    sched = _row_to_schedule(raw)
                    ev = evaluator(sched)
                    last_created_job_id: str | None = None
                    for occ in ev.occurrences_to_emit:
                        job_id = str(uuid4())
                        occ_key = format_occurrence_key(str(sched.id), sched.scheduleVersion, occ)
                        meta = (
                            {"coalescedMissedCount": ev.missed_count} if ev.missed_count > 0 else {}
                        )
                        cur_ins = await active_conn.execute(
                            insert_job_sql,
                            (
                                job_id,
                                str(sched.id),
                                str(sched.pipelineId),
                                sched.scheduleVersion,
                                occ,
                                occ_key,
                                Jsonb(meta),
                            ),
                        )
                        ins_row = await cur_ins.fetchone()
                        if ins_row is not None:
                            last_created_job_id = str(ins_row[0])
                            created_jobs.append(_row_to_job((*ins_row, sched.pipelineName, None)))

                    await active_conn.execute(
                        advance_sql,
                        (
                            ev.next_run_at,
                            ev.last_scheduled_at,
                            ev.missed_count,
                            last_created_job_id,
                            str(sched.id),
                            sched.scheduleVersion,
                        ),
                    )
                return created_jobs
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def claim_pending_jobs(
        self,
        *,
        now_utc: datetime,
        limit: int,
        lease_seconds: int,
        claim_id: str | None = None,
        instance_id: str | None = None,
        max_concurrent_executions: int | None = None,
        conn: Any | None = None,
    ) -> list[tuple[ScheduledExecutionJobResponse, str]]:
        """Atomically enforce global slot capacity and claim due pending jobs."""
        if limit <= 0:
            return []
        worker_claim = claim_id or str(uuid4())
        sql_stmt = """
            WITH picked AS (
                SELECT id
                FROM scheduled_execution_jobs
                WHERE job_status = 'pending'
                  AND scheduled_for <= %s
                ORDER BY scheduled_for ASC, created_at ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            UPDATE scheduled_execution_jobs j
            SET
                job_status = 'claimed',
                claim_id = %s,
                claim_expires_at = NOW() + make_interval(secs => %s),
                claimed_by_instance_id = %s::uuid,
                attempt_count = attempt_count + 1,
                updated_at = NOW()
            FROM picked
            WHERE j.id = picked.id
            RETURNING
                j.id, j.schedule_id, j.pipeline_id, j.schedule_version, j.scheduled_for,
                j.occurrence_key, j.job_status, j.sync_run_id, j.claim_id, j.claim_expires_at,
                j.attempt_count, j.reason_code, j.reason_message, j.metadata,
                j.dispatched_at, j.completed_at, j.created_at, j.updated_at
        """

        async def _run(active_conn: Any) -> list[tuple[ScheduledExecutionJobResponse, str]]:
            try:
                effective_limit = limit
                if max_concurrent_executions is not None:
                    await active_conn.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (GLOBAL_ADMISSION_LOCK_KEY,),
                    )
                    cur_active = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM sync_runs
                        WHERE status IN ('pending', 'running', 'retrying', 'recovering')
                        """
                    )
                    row_active = await cur_active.fetchone()
                    active_count = int(row_active[0]) if row_active and row_active[0] else 0

                    cur_claimed = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM scheduled_execution_jobs
                        WHERE job_status = 'claimed'
                          AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
                        """
                    )
                    row_claimed = await cur_claimed.fetchone()
                    reserved_claims = int(row_claimed[0]) if row_claimed and row_claimed[0] else 0
                    available = max(0, max_concurrent_executions - (active_count + reserved_claims))
                    effective_limit = min(limit, available)
                    if effective_limit <= 0:
                        return []

                cur = await active_conn.execute(
                    sql_stmt,
                    (now_utc, effective_limit, worker_claim, lease_seconds, instance_id),
                )
                rows = await cur.fetchall()
                return [(_row_to_job((*r, None, None)), worker_claim) for r in rows]
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def renew_job_claim(
        self,
        job_id: str,
        *,
        claim_id: str,
        lease_seconds: int,
        instance_id: str | None = None,
        conn: Any | None = None,
    ) -> bool:
        """Renew claim expiry strictly when fenced by `claim_id`, ownership, and unexpired lease."""
        sql_stmt = """
            UPDATE scheduled_execution_jobs
            SET
                claim_expires_at = NOW() + make_interval(secs => %s),
                updated_at = NOW()
            WHERE id = %s
              AND job_status = 'claimed'
              AND claim_id = %s::uuid
              AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
              AND (
                  %s::uuid IS NULL
                  OR claimed_by_instance_id IS NULL
                  OR claimed_by_instance_id = %s::uuid
              )
        """

        async def _run(active_conn: Any) -> bool:
            try:
                cur = await active_conn.execute(
                    sql_stmt, (lease_seconds, job_id, claim_id, instance_id, instance_id)
                )
                return bool(cur.rowcount and cur.rowcount > 0)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def release_job_claim(
        self,
        job_id: str,
        *,
        claim_id: str,
        conn: Any | None = None,
    ) -> bool:
        """Reset a fenced claimed job cleanly back to pending without counting as failure."""
        sql_stmt = """
            UPDATE scheduled_execution_jobs
            SET
                job_status = 'pending',
                claim_id = NULL,
                claim_expires_at = NULL,
                claimed_by_instance_id = NULL,
                attempt_count = GREATEST(0, attempt_count - 1),
                updated_at = NOW()
            WHERE id = %s
              AND job_status = 'claimed'
              AND claim_id = %s::uuid
        """

        async def _run(active_conn: Any) -> bool:
            try:
                cur = await active_conn.execute(sql_stmt, (job_id, claim_id))
                return bool(cur.rowcount and cur.rowcount > 0)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def release_instance_claims(
        self,
        instance_id: str,
        *,
        conn: Any | None = None,
    ) -> dict[str, int]:
        """Release or reconcile any claims still held by `instance_id` on clean shutdown."""
        select_sql = """
            SELECT j.id, j.schedule_id
            FROM scheduled_execution_jobs j
            WHERE j.job_status = 'claimed'
              AND j.claimed_by_instance_id = %s::uuid
            FOR UPDATE OF j SKIP LOCKED
        """

        async def _run(active_conn: Any) -> dict[str, int]:
            reconciled = 0
            released = 0
            try:
                cur = await active_conn.execute(select_sql, (instance_id,))
                rows = await cur.fetchall()
                for job_id_val, sched_id_val in rows:
                    jid = str(job_id_val)
                    cur_run = await active_conn.execute(
                        "SELECT id FROM sync_runs WHERE scheduled_job_id = %s",
                        (jid,),
                    )
                    run_row = await cur_run.fetchone()
                    if run_row is not None:
                        rid = str(run_row[0])
                        await active_conn.execute(
                            """
                            UPDATE scheduled_execution_jobs
                            SET
                                job_status = 'dispatched',
                                sync_run_id = %s,
                                dispatched_at = COALESCE(dispatched_at, NOW()),
                                completed_at = COALESCE(completed_at, NOW()),
                                claim_id = NULL,
                                claim_expires_at = NULL,
                                claimed_by_instance_id = NULL,
                                updated_at = NOW()
                            WHERE id = %s
                            """,
                            (rid, jid),
                        )
                        if sched_id_val is not None:
                            await active_conn.execute(
                                """
                                UPDATE pipeline_schedules
                                SET
                                    last_run_id = %s,
                                    last_job_id = %s,
                                    last_job_status = 'dispatched',
                                    last_dispatched_at = COALESCE(last_dispatched_at, NOW()),
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (rid, jid, str(sched_id_val)),
                            )
                        reconciled += 1
                    else:
                        await active_conn.execute(
                            """
                            UPDATE scheduled_execution_jobs
                            SET
                                job_status = 'pending',
                                claim_id = NULL,
                                claim_expires_at = NULL,
                                claimed_by_instance_id = NULL,
                                attempt_count = GREATEST(0, attempt_count - 1),
                                updated_at = NOW()
                            WHERE id = %s
                            """,
                            (jid,),
                        )
                        released += 1
                return {"reconciledDispatched": reconciled, "releasedPending": released}
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def reclaim_expired_claims(
        self,
        *,
        max_dispatch_attempts: int,
        force_reclaim_unexpired: bool = False,
        conn: Any | None = None,
    ) -> dict[str, int]:
        """Reconcile expired job claims cleanly without stealing active worker leases."""
        where_filter = (
            "j.job_status = 'claimed'"
            if force_reclaim_unexpired
            else ("j.job_status = 'claimed' AND j.claim_expires_at < NOW()")
        )
        select_sql = (
            "SELECT j.id, j.schedule_id, j.attempt_count "
            "FROM scheduled_execution_jobs j WHERE __WHERE__ "
            "ORDER BY j.claim_expires_at ASC NULLS FIRST FOR UPDATE OF j SKIP LOCKED"
        ).replace("__WHERE__", where_filter)

        async def _run(active_conn: Any) -> dict[str, int]:
            reconciled_dispatched = 0
            reset_pending = 0
            marked_failed = 0
            try:
                cur = await active_conn.execute(select_sql)
                rows = await cur.fetchall()
                for job_id_val, sched_id_val, attempts_val in rows:
                    jid = str(job_id_val)
                    cur_run = await active_conn.execute(
                        "SELECT id FROM sync_runs WHERE scheduled_job_id = %s",
                        (jid,),
                    )
                    run_row = await cur_run.fetchone()
                    if run_row is not None:
                        rid = str(run_row[0])
                        await active_conn.execute(
                            """
                            UPDATE scheduled_execution_jobs
                            SET
                                job_status = 'dispatched',
                                sync_run_id = %s,
                                dispatched_at = COALESCE(dispatched_at, NOW()),
                                completed_at = COALESCE(completed_at, NOW()),
                                claim_id = NULL,
                                claim_expires_at = NULL,
                                claimed_by_instance_id = NULL,
                                updated_at = NOW()
                            WHERE id = %s
                            """,
                            (rid, jid),
                        )
                        if sched_id_val is not None:
                            await active_conn.execute(
                                """
                                UPDATE pipeline_schedules
                                SET
                                    last_run_id = %s,
                                    last_job_id = %s,
                                    last_job_status = 'dispatched',
                                    last_dispatched_at = COALESCE(last_dispatched_at, NOW()),
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (rid, jid, str(sched_id_val)),
                            )
                        reconciled_dispatched += 1
                    elif int(attempts_val or 0) >= max_dispatch_attempts:
                        await active_conn.execute(
                            """
                            UPDATE scheduled_execution_jobs
                            SET
                                job_status = 'failed',
                                reason_code = 'DISPATCH_ATTEMPTS_EXHAUSTED',
                                reason_message = %s,
                                claim_id = NULL,
                                claim_expires_at = NULL,
                                claimed_by_instance_id = NULL,
                                completed_at = NOW(),
                                updated_at = NOW()
                            WHERE id = %s
                            """,
                            (
                                f"Job exceeded {max_dispatch_attempts} dispatch attempts.",
                                jid,
                            ),
                        )
                        if sched_id_val is not None:
                            await active_conn.execute(
                                """
                                UPDATE pipeline_schedules
                                SET last_job_id = %s, last_job_status = 'failed', updated_at = NOW()
                                WHERE id = %s
                                """,
                                (jid, str(sched_id_val)),
                            )
                        marked_failed += 1
                    else:
                        await active_conn.execute(
                            """
                            UPDATE scheduled_execution_jobs
                            SET
                                job_status = 'pending',
                                claim_id = NULL,
                                claim_expires_at = NULL,
                                claimed_by_instance_id = NULL,
                                updated_at = NOW()
                            WHERE id = %s
                            """,
                            (jid,),
                        )
                        reset_pending += 1
                return {
                    "reconciledDispatched": reconciled_dispatched,
                    "resetPending": reset_pending,
                    "markedFailed": marked_failed,
                }
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def complete_job_terminal(
        self,
        job_id: str,
        *,
        claim_id: str,
        job_status: ScheduledJobStatus,
        schedule_id: str | None,
        reason_code: str,
        reason_message: str,
        increment_skipped: bool = False,
        conn: Any | None = None,
    ) -> ScheduledExecutionJobResponse:
        """Transition a fenced, unexpired claimed job to skipped, failed, or cancelled."""
        upd_job_sql = """
            UPDATE scheduled_execution_jobs
            SET
                job_status = %s,
                reason_code = %s,
                reason_message = %s,
                claim_id = NULL,
                claim_expires_at = NULL,
                claimed_by_instance_id = NULL,
                completed_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
              AND job_status = 'claimed'
              AND claim_id = %s::uuid
              AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
            RETURNING __COLS__
        """.replace("__COLS__", _RAW_JOB_RET_COLS)

        async def _run(active_conn: Any) -> ScheduledExecutionJobResponse:
            try:
                cur = await active_conn.execute(
                    upd_job_sql,
                    (job_status, reason_code, reason_message[:500], job_id, claim_id),
                )
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseConflictError(
                        "Scheduled job claim is stale or no longer active.",
                        error_code="STALE_JOB_CLAIM",
                    )
                if schedule_id is not None:
                    await active_conn.execute(
                        """
                        UPDATE pipeline_schedules
                        SET
                            last_job_id = %s,
                            last_job_status = %s,
                            skipped_occurrence_count = skipped_occurrence_count + %s,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id, job_status, 1 if increment_skipped else 0, schedule_id),
                    )
                return _row_to_job((*row, None, None))
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def atomic_dispatch_run(
        self,
        *,
        job_id: str,
        claim_id: str,
        schedule_id: str | None,
        scheduled_for: datetime,
        dispatch_delay_ms: int,
        pipeline_id: str,
        pipeline_version: int,
        mapping_id: str,
        mapping_version: int,
        sync_mode: PipelineSyncMode,
        write_strategy: PipelineWriteStrategy,
        source_connection_id: str,
        source_object_key: str,
        destination_connection_id: str,
        destination_object_key: str,
        execution_snapshot: dict[str, Any],
        execution_metadata: dict[str, Any],
        cursor_strategy: IncrementalCursorStrategy | None,
        cursor_field_path: str | None,
        cursor_before: str | None,
        max_retries: int,
        idempotency_mode: str | None,
        expected_schedule_version: int | None = None,
        max_concurrent_executions: int | None = None,
        owner_instance_id: str | None = None,
        conn: Any | None = None,
    ) -> tuple[SyncRunResponse, ScheduledExecutionJobResponse]:
        """Atomically verify eligibility/capacity, create a pending run, and dispatch job."""
        run_id = str(uuid4())
        insert_run_sql = """
            INSERT INTO sync_runs (
                id, pipeline_id, pipeline_version, mapping_id, mapping_version,
                trigger_type, status, sync_mode, write_strategy,
                source_connection_id, source_object_key,
                destination_connection_id, destination_object_key,
                execution_snapshot, execution_metadata,
                cursor_strategy, cursor_field_path, cursor_before,
                max_retries, idempotency_mode,
                schedule_id, scheduled_job_id, scheduled_for, dispatch_delay_ms,
                owner_instance_id, initiated_by_user_id, initiated_by_type
            )
            VALUES (
                %s, %s, %s, %s, %s,
                'scheduled', 'pending', %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s, %s::uuid, NULL, 'scheduler'
            )
            RETURNING __RET__
        """.replace("__RET__", _RUN_RETURNING_COLS)

        upd_job_sql = """
            UPDATE scheduled_execution_jobs
            SET
                job_status = 'dispatched',
                sync_run_id = %s,
                claim_id = NULL,
                claim_expires_at = NULL,
                claimed_by_instance_id = NULL,
                dispatched_at = NOW(),
                completed_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
              AND job_status = 'claimed'
              AND claim_id = %s::uuid
              AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
            RETURNING __COLS__
        """.replace("__COLS__", _RAW_JOB_RET_COLS)

        async def _run(
            active_conn: Any,
        ) -> tuple[SyncRunResponse, ScheduledExecutionJobResponse]:
            try:
                await active_conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (GLOBAL_ADMISSION_LOCK_KEY,),
                )

                # 1. Verify claim ownership & unexpired lease under lock
                cur_chk_job = await active_conn.execute(
                    """
                    SELECT schedule_id, schedule_version
                    FROM scheduled_execution_jobs
                    WHERE id = %s
                      AND job_status = 'claimed'
                      AND claim_id = %s::uuid
                      AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
                    FOR UPDATE
                    """,
                    (job_id, claim_id),
                )
                chk_job_row = await cur_chk_job.fetchone()
                if chk_job_row is None:
                    raise DatabaseConflictError(
                        "Scheduled job claim expired or was superseded before dispatch.",
                        error_code="STALE_JOB_CLAIM",
                    )

                db_sched_id = str(chk_job_row[0]) if chk_job_row[0] is not None else None
                db_sched_ver = int(chk_job_row[1])

                # 2. Verify live schedule presence, enabled status & version
                if db_sched_id is None or (schedule_id is not None and db_sched_id != schedule_id):
                    raise DatabaseConflictError(
                        "Schedule was deleted before job dispatch.",
                        error_code="SCHEDULE_DISABLED_OR_UPDATED",
                    )
                cur_sched = await active_conn.execute(
                    """
                    SELECT is_enabled, schedule_version
                    FROM pipeline_schedules
                    WHERE id = %s
                    FOR SHARE
                    """,
                    (db_sched_id,),
                )
                sched_row = await cur_sched.fetchone()
                expected_ver = expected_schedule_version or db_sched_ver
                if sched_row is None or not bool(sched_row[0]) or int(sched_row[1]) != expected_ver:
                    raise DatabaseConflictError(
                        "Schedule was disabled or modified before job dispatch.",
                        error_code="SCHEDULE_DISABLED_OR_UPDATED",
                    )

                # 3. Verify live pipeline eligibility inside the same transaction
                cur_pipe = await active_conn.execute(
                    """
                    SELECT status, is_enabled
                    FROM pipelines
                    WHERE id = %s
                    FOR SHARE
                    """,
                    (pipeline_id,),
                )
                pipe_row = await cur_pipe.fetchone()
                if pipe_row is None or str(pipe_row[0]) != "ready" or not bool(pipe_row[1]):
                    pipe_status = str(pipe_row[0]) if pipe_row is not None else "missing"
                    err_code = (
                        "ARCHIVED_PIPELINE"
                        if pipe_status == "archived"
                        else "PIPELINE_NOT_ELIGIBLE"
                    )
                    raise DatabaseConflictError(
                        f"Pipeline is not eligible for scheduled dispatch (status={pipe_status}).",
                        error_code=err_code,
                    )

                # 4. Verify per-pipeline overlap policy authoritatively
                cur_block = await active_conn.execute(
                    """
                    SELECT id, status
                    FROM sync_runs
                    WHERE pipeline_id = %s
                      AND status IN (
                          'pending', 'running', 'retrying', 'recovering', 'intervention_required'
                      )
                    LIMIT 1
                    """,
                    (pipeline_id,),
                )
                if await cur_block.fetchone() is not None:
                    raise DatabaseConflictError(
                        "Another execution run or intervention state blocks dispatch.",
                        error_code="PIPELINE_RUN_ALREADY_ACTIVE",
                    )

                # 5. Verify global concurrency capacity (excluding this job converting to run)
                if max_concurrent_executions is not None:
                    cur_active = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM sync_runs
                        WHERE status IN ('pending', 'running', 'retrying', 'recovering')
                        """
                    )
                    row_active = await cur_active.fetchone()
                    active_count = int(row_active[0]) if row_active and row_active[0] else 0

                    cur_other_claimed = await active_conn.execute(
                        """
                        SELECT COUNT(*) FROM scheduled_execution_jobs
                        WHERE job_status = 'claimed'
                          AND id <> %s
                          AND (claim_expires_at IS NULL OR claim_expires_at >= NOW())
                        """,
                        (job_id,),
                    )
                    row_other = await cur_other_claimed.fetchone()
                    other_claimed = int(row_other[0]) if row_other and row_other[0] else 0

                    if active_count + other_claimed >= max_concurrent_executions:
                        raise DatabaseConflictError(
                            f"Global execution concurrency limit ({max_concurrent_executions}) "
                            "is saturated.",
                            error_code="GLOBAL_CONCURRENCY_LIMIT_REACHED",
                        )

                cur_run = await active_conn.execute(
                    insert_run_sql,
                    (
                        run_id,
                        pipeline_id,
                        pipeline_version,
                        mapping_id,
                        mapping_version,
                        sync_mode,
                        write_strategy,
                        source_connection_id,
                        source_object_key,
                        destination_connection_id,
                        destination_object_key,
                        Jsonb(execution_snapshot),
                        Jsonb(execution_metadata),
                        cursor_strategy,
                        cursor_field_path,
                        cursor_before,
                        max(0, max_retries),
                        idempotency_mode,
                        schedule_id,
                        job_id,
                        scheduled_for,
                        max(0, dispatch_delay_ms),
                        owner_instance_id,
                    ),
                )
                run_row = await cur_run.fetchone()
                if run_row is None:
                    raise DatabaseError("Expected pending scheduled sync run was not created.")

                cur_job = await active_conn.execute(upd_job_sql, (run_id, job_id, claim_id))
                job_row = await cur_job.fetchone()
                if job_row is None:
                    raise DatabaseConflictError(
                        "Scheduled job claim expired or was revoked before dispatch.",
                        error_code="STALE_JOB_CLAIM",
                    )

                if schedule_id is not None:
                    await active_conn.execute(
                        """
                        UPDATE pipeline_schedules
                        SET
                            last_dispatched_at = NOW(),
                            last_job_id = %s,
                            last_run_id = %s,
                            last_job_status = 'dispatched',
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (job_id, run_id, schedule_id),
                    )
                return _row_to_run(run_row), _row_to_job((*job_row, None, None))
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def get_blocking_run_for_pipeline(
        self, pipeline_id: str, *, conn: Any | None = None
    ) -> tuple[str, str] | None:
        """Return (run_id, status) if an active or intervention_required run blocks dispatch."""
        sql_stmt = """
            SELECT id, status
            FROM sync_runs
            WHERE pipeline_id = %s
              AND status IN (
                  'pending', 'running', 'retrying', 'recovering', 'intervention_required'
              )
            ORDER BY created_at DESC
            LIMIT 1
        """

        async def _run(active_conn: Any) -> tuple[str, str] | None:
            try:
                cur = await active_conn.execute(sql_stmt, (pipeline_id,))
                row = await cur.fetchone()
                return (str(row[0]), str(row[1])) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def upsert_runtime_heartbeat(
        self,
        *,
        worker_running: bool,
        last_poll_at: datetime | None,
        last_successful_poll_at: datetime | None,
        last_error_code: str | None,
        last_error_message: str | None,
        instance_id: str | None = None,
        lease_seconds: float | None = None,
        conn: Any | None = None,
    ) -> None:
        """Persist bounded scheduler operational heartbeat and leader lease ownership."""
        lease_val = (
            max(1.0, float(lease_seconds))
            if (worker_running and lease_seconds is not None)
            else None
        )
        sql_stmt = """
            INSERT INTO scheduler_runtime_state (
                singleton_id, worker_running, last_poll_at, last_successful_poll_at,
                last_heartbeat_at, last_error_code, last_error_message,
                owner_instance_id, lease_expires_at, updated_at
            )
            VALUES (
                1, %s, %s, %s, NOW(), %s, %s,
                CASE WHEN %s THEN %s::uuid ELSE NULL END,
                CASE WHEN %s AND %s::double precision IS NOT NULL
                    THEN NOW() + make_interval(secs => %s::double precision)
                    ELSE NULL
                END,
                NOW()
            )
            ON CONFLICT (singleton_id) DO UPDATE SET
                worker_running = EXCLUDED.worker_running,
                last_poll_at = COALESCE(
                    EXCLUDED.last_poll_at,
                    scheduler_runtime_state.last_poll_at
                ),
                last_successful_poll_at = COALESCE(
                    EXCLUDED.last_successful_poll_at,
                    scheduler_runtime_state.last_successful_poll_at
                ),
                last_heartbeat_at = NOW(),
                last_error_code = EXCLUDED.last_error_code,
                last_error_message = EXCLUDED.last_error_message,
                owner_instance_id = CASE
                    WHEN EXCLUDED.worker_running THEN COALESCE(
                        EXCLUDED.owner_instance_id,
                        scheduler_runtime_state.owner_instance_id
                    )
                    ELSE NULL
                END,
                lease_expires_at = EXCLUDED.lease_expires_at,
                updated_at = NOW()
            WHERE scheduler_runtime_state.owner_instance_id IS NULL
               OR %s::uuid IS NULL
               OR scheduler_runtime_state.owner_instance_id = %s::uuid
               OR scheduler_runtime_state.lease_expires_at IS NULL
               OR scheduler_runtime_state.lease_expires_at < NOW()
        """

        async def _run(active_conn: Any) -> None:
            try:
                await active_conn.execute(
                    sql_stmt,
                    (
                        worker_running,
                        last_poll_at,
                        last_successful_poll_at,
                        last_error_code,
                        last_error_message[:500] if last_error_message else None,
                        worker_running,
                        instance_id,
                        worker_running,
                        lease_val,
                        lease_val,
                        instance_id,
                        instance_id,
                    ),
                )
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            await _run(conn)
            return
        async with self.transaction() as tx_conn:
            await _run(tx_conn)

    async def get_scheduler_diagnostics(self, *, conn: Any | None = None) -> dict[str, Any]:
        """Compute bounded scheduler backlog, active run, and next-due counts from PostgreSQL."""
        sql_stmt = """
            SELECT
                (SELECT COUNT(*) FROM pipeline_schedules WHERE is_enabled = TRUE),
                (SELECT COUNT(*) FROM scheduled_execution_jobs WHERE job_status = 'pending'),
                (SELECT COUNT(*) FROM scheduled_execution_jobs WHERE job_status = 'claimed'),
                (
                    SELECT COUNT(*) FROM sync_runs
                    WHERE trigger_type = 'scheduled'
                      AND status IN ('pending', 'running', 'retrying', 'recovering')
                ),
                (SELECT COALESCE(SUM(missed_occurrence_count), 0) FROM pipeline_schedules),
                (SELECT COALESCE(SUM(skipped_occurrence_count), 0) FROM pipeline_schedules),
                (
                    SELECT MIN(next_run_at) FROM pipeline_schedules
                    WHERE is_enabled = TRUE AND next_run_at IS NOT NULL
                ),
                (SELECT last_poll_at FROM scheduler_runtime_state WHERE singleton_id = 1),
                (
                    SELECT last_successful_poll_at
                    FROM scheduler_runtime_state
                    WHERE singleton_id = 1
                ),
                (SELECT last_heartbeat_at FROM scheduler_runtime_state WHERE singleton_id = 1),
                (SELECT last_error_code FROM scheduler_runtime_state WHERE singleton_id = 1),
                (SELECT last_error_message FROM scheduler_runtime_state WHERE singleton_id = 1),
                (SELECT worker_running FROM scheduler_runtime_state WHERE singleton_id = 1),
                (SELECT owner_instance_id FROM scheduler_runtime_state WHERE singleton_id = 1),
                (SELECT lease_expires_at FROM scheduler_runtime_state WHERE singleton_id = 1)
        """

        async def _run(active_conn: Any) -> dict[str, Any]:
            try:
                cur = await active_conn.execute(sql_stmt)
                row = await cur.fetchone()
                assert row is not None
                return {
                    "enabledScheduleCount": int(row[0] or 0),
                    "pendingJobCount": int(row[1] or 0),
                    "claimedJobCount": int(row[2] or 0),
                    "activeScheduledExecutionCount": int(row[3] or 0),
                    "missedOccurrenceCount": int(row[4] or 0),
                    "skippedOccurrenceCount": int(row[5] or 0),
                    "nextScheduledExecutionAt": _as_utc(row[6]) if row[6] is not None else None,
                    "lastPollAt": _as_utc(row[7]) if row[7] is not None else None,
                    "lastSuccessfulPollAt": _as_utc(row[8]) if row[8] is not None else None,
                    "lastHeartbeatAt": _as_utc(row[9]) if row[9] is not None else None,
                    "lastErrorCode": str(row[10]) if row[10] is not None else None,
                    "lastErrorMessage": str(row[11]) if row[11] is not None else None,
                    "dbWorkerRunning": bool(row[12]) if row[12] is not None else False,
                    "dbOwnerInstanceId": str(row[13]) if row[13] is not None else None,
                    "dbLeaseExpiresAt": _as_utc(row[14]) if row[14] is not None else None,
                }
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)
