"""Asynchronous PostgreSQL repository for Task 10 monitoring queries and aggregations."""

from datetime import UTC, datetime
from typing import Any, cast

from app.db.errors import DatabaseError
from app.repositories.base import BaseRepository, escape_like_pattern, translate_db_error
from app.repositories.sync_runs import _RUN_SELECT_COLS, _row_to_run
from app.schemas.connection_test import ConnectorType
from app.schemas.monitoring import (
    ConnectorMetricsBreakdown,
    MonitoringTrendBucket,
    RunSortField,
    SortOrder,
    StatusCountBreakdown,
)
from app.schemas.pipelines import PipelineSyncMode
from app.schemas.sync_runs import SyncRunResponse, SyncRunStatus, SyncRunTriggerType

_SORT_SQL_MAP: dict[RunSortField, str] = {
    "created_at": "r.created_at",
    "started_at": "COALESCE(r.started_at, r.created_at)",
    "duration_ms": "COALESCE(r.duration_ms, -1)",
}


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _build_run_filter_sql(
    *,
    pipeline_id: str | None = None,
    status_filter: SyncRunStatus | None = None,
    connector_type: str | None = None,
    sync_mode: PipelineSyncMode | None = None,
    trigger_type: SyncRunTriggerType | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    search_query: str | None = None,
    window_hours: int | None = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = ["1 = 1"]
    params: list[Any] = []

    if window_hours is not None:
        clauses.append("r.created_at >= NOW() - make_interval(hours => %s)")
        params.append(max(1, min(window_hours, 2160)))
    if pipeline_id is not None:
        clauses.append("r.pipeline_id = %s")
        params.append(pipeline_id)
    if status_filter is not None:
        clauses.append("r.status = %s")
        params.append(status_filter)
    if connector_type is not None and connector_type.strip():
        conn_val = connector_type.strip()
        clauses.append(
            "(r.execution_snapshot->>'sourceConnectorType' = %s "
            "OR r.execution_snapshot->>'destinationConnectorType' = %s)"
        )
        params.extend([conn_val, conn_val])
    if sync_mode is not None:
        clauses.append("r.sync_mode = %s")
        params.append(sync_mode)
    if trigger_type is not None:
        clauses.append("r.trigger_type = %s")
        params.append(trigger_type)
    if start_at is not None:
        clauses.append("r.created_at >= %s")
        params.append(start_at)
    if end_at is not None:
        clauses.append("r.created_at <= %s")
        params.append(end_at)
    if search_query is not None and search_query.strip():
        escaped = escape_like_pattern(search_query.strip())
        pattern = f"%{escaped}%"
        clauses.append(
            "(p.name ILIKE %s ESCAPE '\\' "
            "OR r.source_object_key ILIKE %s ESCAPE '\\' "
            "OR r.destination_object_key ILIKE %s ESCAPE '\\' "
            "OR COALESCE(r.error_code, '') ILIKE %s ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern, pattern])

    return " AND ".join(clauses), params


def _build_rates(counts: StatusCountBreakdown) -> tuple[float | None, float | None]:
    settled = counts.completed + counts.failed + counts.cancelled + counts.interventionRequired
    if settled == 0:
        return None, None
    success_rate = round(100.0 * counts.completed / settled, 2)
    failure_rate = round(100.0 * (counts.failed + counts.interventionRequired) / settled, 2)
    return success_rate, failure_rate


class MonitoringRepository(BaseRepository):
    """Repository executing bounded run history search and SQL-level metric aggregations."""

    async def list_global_runs(
        self,
        *,
        pipeline_id: str | None = None,
        status_filter: SyncRunStatus | None = None,
        connector_type: str | None = None,
        sync_mode: PipelineSyncMode | None = None,
        trigger_type: SyncRunTriggerType | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        sort_by: RunSortField = "created_at",
        sort_order: SortOrder = "desc",
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[SyncRunResponse], int]:
        """Query global filtered, sorted, paginated execution run history."""
        where_sql, params = _build_run_filter_sql(
            pipeline_id=pipeline_id,
            status_filter=status_filter,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
            start_at=start_at,
            end_at=end_at,
            search_query=search_query,
        )
        sort_col = _SORT_SQL_MAP.get(sort_by, "r.created_at")
        direction = "ASC" if sort_order == "asc" else "DESC"

        count_sql = (
            "SELECT COUNT(*) FROM sync_runs r JOIN pipelines p ON p.id = r.pipeline_id "
            "WHERE __WHERE__"
        ).replace("__WHERE__", where_sql)
        list_sql = (
            "SELECT __SEL__ FROM sync_runs r JOIN pipelines p ON p.id = r.pipeline_id "
            "LEFT JOIN users u_init ON u_init.id = r.initiated_by_user_id "
            "WHERE __WHERE__ ORDER BY __SORT__ __DIR__, r.id __DIR__ LIMIT %s OFFSET %s"
        )
        list_sql = (
            list_sql.replace("__SEL__", _RUN_SELECT_COLS)
            .replace("__WHERE__", where_sql)
            .replace("__SORT__", sort_col)
            .replace("__DIR__", direction)
        )

        async def _run(active_conn: Any) -> tuple[list[SyncRunResponse], int]:
            try:
                cur_cnt = await active_conn.execute(count_sql, tuple(params))
                row_cnt = await cur_cnt.fetchone()
                total = int(row_cnt[0]) if row_cnt else 0
                cur_rows = await active_conn.execute(list_sql, (*params, limit, offset))
                rows = await cur_rows.fetchall()
                return [_row_to_run(r) for r in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def get_aggregated_metrics(
        self,
        *,
        window_hours: int = 168,
        pipeline_id: str | None = None,
        connector_type: str | None = None,
        sync_mode: PipelineSyncMode | None = None,
        trigger_type: SyncRunTriggerType | None = None,
        conn: Any | None = None,
    ) -> dict[str, Any]:
        """Compute bounded status breakdown, rates, percentiles, and trends from PostgreSQL."""
        where_sql, params = _build_run_filter_sql(
            window_hours=window_hours,
            pipeline_id=pipeline_id,
            connector_type=connector_type,
            sync_mode=sync_mode,
            trigger_type=trigger_type,
        )
        bucket_unit = "hour" if window_hours <= 48 else "day"

        summary_sql = (
            """
            SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE r.status = 'pending'),
                COUNT(*) FILTER (WHERE r.status = 'running'),
                COUNT(*) FILTER (WHERE r.status = 'retrying'),
                COUNT(*) FILTER (WHERE r.status = 'recovering'),
                COUNT(*) FILTER (WHERE r.status = 'completed'),
                COUNT(*) FILTER (WHERE r.status = 'failed'),
                COUNT(*) FILTER (WHERE r.status = 'cancelled'),
                COUNT(*) FILTER (WHERE r.status = 'intervention_required'),
                MAX(r.created_at),
                MAX(r.finished_at) FILTER (WHERE r.status = 'completed'),
                AVG(r.duration_ms) FILTER (WHERE r.duration_ms IS NOT NULL),
                percentile_cont(0.50) WITHIN GROUP (ORDER BY r.duration_ms)
                    FILTER (WHERE r.duration_ms IS NOT NULL),
                percentile_cont(0.95) WITHIN GROUP (ORDER BY r.duration_ms)
                    FILTER (WHERE r.duration_ms IS NOT NULL),
                COALESCE(SUM(r.rows_extracted), 0),
                COALESCE(SUM(r.rows_inserted + r.rows_updated + r.rows_skipped), 0),
                COALESCE(SUM(r.rows_failed), 0),
                COALESCE(
                    SUM(r.duration_ms)
                    FILTER (WHERE r.duration_ms IS NOT NULL AND r.duration_ms > 0),
                    0
                ),
                COALESCE(SUM(r.retry_attempt), 0),
                COALESCE(SUM(r.recovery_count), 0),
                COUNT(*) FILTER (WHERE r.trigger_type = 'scheduled'),
                COUNT(*) FILTER (WHERE r.trigger_type = 'manual'),
                AVG(r.dispatch_delay_ms) FILTER (WHERE r.dispatch_delay_ms IS NOT NULL)
            FROM sync_runs r
            JOIN pipelines p ON p.id = r.pipeline_id
            WHERE __WHERE__
            """
        ).replace("__WHERE__", where_sql)

        trend_sql = (
            (
                """
            SELECT
                date_trunc('__BUCKET__', r.created_at) AS bucket,
                COUNT(*),
                COUNT(*) FILTER (WHERE r.status = 'completed'),
                COUNT(*) FILTER (WHERE r.status = 'failed' OR r.status = 'intervention_required'),
                COUNT(*) FILTER (WHERE r.status = 'cancelled'),
                COALESCE(SUM(r.rows_inserted + r.rows_updated + r.rows_skipped), 0),
                AVG(r.duration_ms) FILTER (WHERE r.duration_ms IS NOT NULL)
            FROM sync_runs r
            JOIN pipelines p ON p.id = r.pipeline_id
            WHERE __WHERE__
            GROUP BY bucket
            ORDER BY bucket ASC
            LIMIT 90
            """
            )
            .replace("__WHERE__", where_sql)
            .replace("__BUCKET__", bucket_unit)
        )

        connector_sql = (
            """
            SELECT
                r.execution_snapshot->>'sourceConnectorType' AS src_type,
                r.execution_snapshot->>'destinationConnectorType' AS dst_type,
                COUNT(*),
                COUNT(*) FILTER (WHERE r.status = 'completed'),
                COUNT(*) FILTER (WHERE r.status = 'failed' OR r.status = 'intervention_required'),
                COALESCE(SUM(r.rows_inserted + r.rows_updated + r.rows_skipped), 0)
            FROM sync_runs r
            JOIN pipelines p ON p.id = r.pipeline_id
            WHERE __WHERE__
            GROUP BY src_type, dst_type
            ORDER BY COUNT(*) DESC, src_type ASC, dst_type ASC
            LIMIT 25
            """
        ).replace("__WHERE__", where_sql)

        async def _run(active_conn: Any) -> dict[str, Any]:
            try:
                cur_s = await active_conn.execute(summary_sql, tuple(params))
                row_s = await cur_s.fetchone()
                assert row_s is not None

                counts = StatusCountBreakdown(
                    total=int(row_s[0] or 0),
                    pending=int(row_s[1] or 0),
                    running=int(row_s[2] or 0),
                    retrying=int(row_s[3] or 0),
                    recovering=int(row_s[4] or 0),
                    completed=int(row_s[5] or 0),
                    failed=int(row_s[6] or 0),
                    cancelled=int(row_s[7] or 0),
                    interventionRequired=int(row_s[8] or 0),
                )
                success_rate, failure_rate = _build_rates(counts)
                total_ext = int(row_s[14] or 0)
                total_comm = int(row_s[15] or 0)
                total_failed_rows = int(row_s[16] or 0)
                total_dur_ms = int(row_s[17] or 0)
                throughput = (
                    round(total_ext / (total_dur_ms / 1000.0), 2)
                    if total_dur_ms > 0 and counts.total > 0
                    else None
                )

                cur_t = await active_conn.execute(trend_sql, tuple(params))
                trend_rows = await cur_t.fetchall()
                trend = [
                    MonitoringTrendBucket(
                        bucketStart=_as_utc(tr[0]),
                        totalRuns=int(tr[1] or 0),
                        completedRuns=int(tr[2] or 0),
                        failedRuns=int(tr[3] or 0),
                        cancelledRuns=int(tr[4] or 0),
                        rowsProcessed=int(tr[5] or 0),
                        avgDurationMs=(round(float(tr[6]), 2) if tr[6] is not None else None),
                    )
                    for tr in trend_rows
                ]

                connectors: list[ConnectorMetricsBreakdown] = []
                if pipeline_id is None:
                    cur_c = await active_conn.execute(connector_sql, tuple(params))
                    conn_rows = await cur_c.fetchall()
                    connectors = [
                        ConnectorMetricsBreakdown(
                            sourceConnectorType=cast(
                                ConnectorType | None, str(cr[0]) if cr[0] else None
                            ),
                            destinationConnectorType=cast(
                                ConnectorType | None, str(cr[1]) if cr[1] else None
                            ),
                            totalRuns=int(cr[2] or 0),
                            completedRuns=int(cr[3] or 0),
                            failedRuns=int(cr[4] or 0),
                            rowsProcessed=int(cr[5] or 0),
                        )
                        for cr in conn_rows
                    ]

                return {
                    "statusCounts": counts,
                    "successRatePercent": success_rate,
                    "failureRatePercent": failure_rate,
                    "lastRunAt": _as_utc(row_s[9]) if row_s[9] is not None else None,
                    "lastSuccessfulRunAt": _as_utc(row_s[10]) if row_s[10] is not None else None,
                    "avgDurationMs": (
                        round(float(row_s[11]), 2) if row_s[11] is not None else None
                    ),
                    "p50DurationMs": (
                        round(float(row_s[12]), 2) if row_s[12] is not None else None
                    ),
                    "p95DurationMs": (
                        round(float(row_s[13]), 2) if row_s[13] is not None else None
                    ),
                    "totalRowsExtracted": total_ext,
                    "totalRowsCommitted": total_comm,
                    "totalRowsFailed": total_failed_rows,
                    "rowsPerSecond": throughput,
                    "totalRetryAttempts": int(row_s[18] or 0),
                    "totalRecoveries": int(row_s[19] or 0),
                    "scheduledRuns": int(row_s[20] or 0),
                    "manualRuns": int(row_s[21] or 0),
                    "avgDispatchDelayMs": (
                        round(float(row_s[22]), 2) if row_s[22] is not None else None
                    ),
                    "recentTrend": trend,
                    "connectorBreakdown": connectors,
                }
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)
