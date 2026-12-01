"""Asynchronous PostgreSQL repository for persistent pipeline configurations."""

from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from app.db.errors import DatabaseConflictError, DatabaseConstraintError, DatabaseError
from app.repositories.base import BaseRepository, translate_db_error
from app.schemas.pipelines import (
    PipelineCreate,
    PipelineResponse,
    PipelineStatus,
    PipelineSyncConfig,
    PipelineSyncMode,
    PipelineUpdate,
    PipelineValidationSummary,
    PipelineWriteConfig,
    PipelineWriteStrategy,
    validate_pipeline_configuration_combination,
)

_INSERT_PIPELINE_SQL = """
    INSERT INTO pipelines (
        id,
        name,
        description,
        source_connection_id,
        source_object_key,
        destination_connection_id,
        destination_object_key,
        mapping_id,
        sync_mode,
        sync_config,
        write_strategy,
        write_config,
        status,
        is_enabled,
        pipeline_version
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
"""

_SELECT_PIPELINE_BY_ID_SQL = """
    SELECT
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
    FROM pipelines
    WHERE id = %s
"""

_SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL = """
    SELECT
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
    FROM pipelines
    WHERE id = %s
    FOR UPDATE
"""

_COUNT_PIPELINES_SQL = """
    SELECT COUNT(*)
    FROM pipelines
    WHERE (%s::uuid IS NULL OR source_connection_id = %s::uuid)
      AND (%s::uuid IS NULL OR destination_connection_id = %s::uuid)
      AND (%s::uuid IS NULL OR mapping_id = %s::uuid)
      AND (%s::text IS NULL OR status = %s)
      AND (%s::boolean IS NULL OR is_enabled = %s::boolean)
      AND (%s::boolean = TRUE OR status <> 'archived')
      AND (
          %s::text IS NULL
          OR name ILIKE %s ESCAPE '\\'
          OR source_object_key ILIKE %s ESCAPE '\\'
          OR destination_object_key ILIKE %s ESCAPE '\\'
          OR COALESCE(description, '') ILIKE %s ESCAPE '\\'
      )
"""

_LIST_PIPELINES_SQL = """
    SELECT
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
    FROM pipelines
    WHERE (%s::uuid IS NULL OR source_connection_id = %s::uuid)
      AND (%s::uuid IS NULL OR destination_connection_id = %s::uuid)
      AND (%s::uuid IS NULL OR mapping_id = %s::uuid)
      AND (%s::text IS NULL OR status = %s)
      AND (%s::boolean IS NULL OR is_enabled = %s::boolean)
      AND (%s::boolean = TRUE OR status <> 'archived')
      AND (
          %s::text IS NULL
          OR name ILIKE %s ESCAPE '\\'
          OR source_object_key ILIKE %s ESCAPE '\\'
          OR destination_object_key ILIKE %s ESCAPE '\\'
          OR COALESCE(description, '') ILIKE %s ESCAPE '\\'
      )
    ORDER BY created_at DESC, id DESC
    LIMIT %s OFFSET %s
"""

_UPDATE_PIPELINE_SQL = """
    UPDATE pipelines
    SET
        name = %s,
        description = %s,
        source_connection_id = %s,
        source_object_key = %s,
        destination_connection_id = %s,
        destination_object_key = %s,
        mapping_id = %s,
        sync_mode = %s,
        sync_config = %s,
        write_strategy = %s,
        write_config = %s,
        status = %s,
        is_enabled = %s,
        pipeline_version = pipeline_version + 1,
        last_validated_mapping_version = NULL,
        last_validated_source_fingerprint = NULL,
        last_validated_destination_fingerprint = NULL,
        validation_summary = NULL,
        updated_at = NOW()
    WHERE id = %s
      AND pipeline_version = %s
    RETURNING
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
"""

_SET_ENABLED_SQL = """
    UPDATE pipelines
    SET
        status = %s,
        is_enabled = %s,
        pipeline_version = pipeline_version + 1,
        last_validated_mapping_version = CASE
            WHEN %s THEN last_validated_mapping_version
            ELSE NULL
        END,
        last_validated_source_fingerprint = CASE
            WHEN %s THEN last_validated_source_fingerprint
            ELSE NULL
        END,
        last_validated_destination_fingerprint = CASE
            WHEN %s THEN last_validated_destination_fingerprint
            ELSE NULL
        END,
        validation_summary = CASE WHEN %s THEN validation_summary ELSE NULL END,
        updated_at = NOW()
    WHERE id = %s
      AND pipeline_version = %s
    RETURNING
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
"""

_ARCHIVE_PIPELINE_SQL = """
    UPDATE pipelines
    SET
        status = 'archived',
        is_enabled = FALSE,
        archived_at = NOW(),
        pipeline_version = pipeline_version + 1,
        updated_at = NOW()
    WHERE id = %s
      AND pipeline_version = %s
    RETURNING
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
"""

_UPDATE_VALIDATION_SQL = """
    UPDATE pipelines
    SET
        status = %s,
        last_validated_mapping_version = %s,
        last_validated_source_fingerprint = %s,
        last_validated_destination_fingerprint = %s,
        validation_summary = %s,
        updated_at = NOW()
    WHERE id = %s
      AND (%s::integer IS NULL OR pipeline_version = %s::integer)
    RETURNING
        id, name, description, source_connection_id, source_object_key,
        destination_connection_id, destination_object_key, mapping_id,
        sync_mode, sync_config, write_strategy, write_config,
        status, is_enabled, pipeline_version,
        last_validated_mapping_version,
        last_validated_source_fingerprint,
        last_validated_destination_fingerprint,
        validation_summary, archived_at, created_at, updated_at
"""

_COUNT_BY_CONNECTION_SQL = """
    SELECT COUNT(*)
    FROM pipelines
    WHERE source_connection_id = %s OR destination_connection_id = %s
"""

_COUNT_BY_MAPPING_SQL = """
    SELECT COUNT(*)
    FROM pipelines
    WHERE mapping_id = %s
"""

_RESET_READY_BY_MAPPING_SQL = """
    UPDATE pipelines
    SET
        status = 'draft',
        updated_at = NOW()
    WHERE mapping_id = %s
      AND status = 'ready'
"""


def _as_utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _escape_like_pattern(query_text: str) -> str:
    return query_text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row_to_pipeline(row: tuple[Any, ...]) -> PipelineResponse:
    sync_cfg = PipelineSyncConfig.model_validate(row[9] if isinstance(row[9], dict) else {})
    write_cfg = PipelineWriteConfig.model_validate(row[11] if isinstance(row[11], dict) else {})
    summary = (
        PipelineValidationSummary.model_validate(row[18]) if isinstance(row[18], dict) else None
    )
    return PipelineResponse(
        id=UUID(str(row[0])),
        name=str(row[1]),
        description=str(row[2]) if row[2] is not None else None,
        sourceConnectionId=UUID(str(row[3])),
        sourceObjectKey=str(row[4]),
        destinationConnectionId=UUID(str(row[5])),
        destinationObjectKey=str(row[6]),
        mappingId=UUID(str(row[7])),
        syncMode=cast(PipelineSyncMode, str(row[8])),
        syncConfig=sync_cfg,
        writeStrategy=cast(PipelineWriteStrategy, str(row[10])),
        writeConfig=write_cfg,
        status=cast(PipelineStatus, str(row[12])),
        isEnabled=bool(row[13]),
        pipelineVersion=int(row[14]),
        lastValidatedMappingVersion=int(row[15]) if row[15] is not None else None,
        lastValidatedSourceFingerprint=str(row[16]) if row[16] is not None else None,
        lastValidatedDestinationFingerprint=str(row[17]) if row[17] is not None else None,
        validationSummary=summary,
        archivedAt=_as_utc_datetime(row[19]) if row[19] is not None else None,
        createdAt=_as_utc_datetime(row[20]),
        updatedAt=_as_utc_datetime(row[21]),
    )


class PipelineRepository(BaseRepository):
    """Repository managing persistent pipeline definitions and optimistic state transitions."""

    async def create(
        self,
        payload: PipelineCreate,
        *,
        pipeline_id: str | None = None,
        conn: Any | None = None,
    ) -> PipelineResponse:
        """Persist a new draft pipeline configuration."""
        record_id = pipeline_id or str(uuid4())
        params = (
            record_id,
            payload.name,
            payload.description,
            str(payload.sourceConnectionId),
            payload.sourceObjectKey,
            str(payload.destinationConnectionId),
            payload.destinationObjectKey,
            str(payload.mappingId),
            payload.syncMode,
            Jsonb(payload.syncConfig.model_dump(mode="json")),
            payload.writeStrategy,
            Jsonb(payload.writeConfig.model_dump(mode="json")),
            "draft",
            True,
            1,
        )

        async def _run(active_conn: Any) -> PipelineResponse:
            try:
                cur = await active_conn.execute(_INSERT_PIPELINE_SQL, params)
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseError("Expected persisted pipeline row was not returned.")
                return _row_to_pipeline(row)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def get_by_id(
        self,
        pipeline_id: str,
        *,
        for_update: bool = False,
        conn: Any | None = None,
    ) -> PipelineResponse | None:
        """Load one pipeline configuration by UUID, or None if not found."""
        query = _SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL if for_update else _SELECT_PIPELINE_BY_ID_SQL

        async def _run(active_conn: Any) -> PipelineResponse | None:
            try:
                cur = await active_conn.execute(query, (pipeline_id,))
                row = await cur.fetchone()
                return _row_to_pipeline(row) if row is not None else None
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def list_pipelines(
        self,
        *,
        source_connection_id: str | None = None,
        destination_connection_id: str | None = None,
        mapping_id: str | None = None,
        status_filter: PipelineStatus | None = None,
        is_enabled: bool | None = None,
        include_archived: bool = False,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
        conn: Any | None = None,
    ) -> tuple[list[PipelineResponse], int]:
        """List and filter saved pipelines with total match count."""
        effective_include_archived = include_archived or (status_filter == "archived")
        cleaned_search = (
            f"%{_escape_like_pattern(search_query.strip())}%"
            if search_query and search_query.strip()
            else None
        )
        filter_params = (
            source_connection_id,
            source_connection_id,
            destination_connection_id,
            destination_connection_id,
            mapping_id,
            mapping_id,
            status_filter,
            status_filter,
            is_enabled,
            is_enabled,
            effective_include_archived,
            cleaned_search,
            cleaned_search,
            cleaned_search,
            cleaned_search,
            cleaned_search,
        )

        async def _run(active_conn: Any) -> tuple[list[PipelineResponse], int]:
            try:
                count_cur = await active_conn.execute(_COUNT_PIPELINES_SQL, filter_params)
                count_row = await count_cur.fetchone()
                total = int(count_row[0]) if count_row is not None else 0

                list_cur = await active_conn.execute(
                    _LIST_PIPELINES_SQL,
                    (*filter_params, limit, offset),
                )
                rows = await list_cur.fetchall()
                return [_row_to_pipeline(row) for row in rows], total
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def update(
        self,
        pipeline_id: str,
        payload: PipelineUpdate,
        *,
        conn: Any | None = None,
    ) -> PipelineResponse | None:
        """Apply partial updates atomically with optimistic concurrency and state preservation."""

        async def _run(active_conn: Any) -> PipelineResponse | None:
            try:
                lock_cur = await active_conn.execute(
                    _SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL,
                    (pipeline_id,),
                )
                row = await lock_cur.fetchone()
                if row is None:
                    return None

                existing = _row_to_pipeline(row)
                if existing.status == "archived":
                    raise DatabaseConflictError(
                        "Archived pipelines cannot be modified.",
                        error_code="ARCHIVED_PIPELINE",
                    )

                if (
                    payload.expectedVersion is not None
                    and existing.pipelineVersion != payload.expectedVersion
                ):
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently; reload the latest version before "
                        "saving.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )

                fields_set = payload.model_fields_set
                next_name = payload.name if payload.name is not None else existing.name
                next_desc = (
                    payload.description if "description" in fields_set else existing.description
                )
                next_src_conn = (
                    payload.sourceConnectionId
                    if payload.sourceConnectionId is not None
                    else existing.sourceConnectionId
                )
                next_src_obj = (
                    payload.sourceObjectKey
                    if payload.sourceObjectKey is not None
                    else existing.sourceObjectKey
                )
                next_dst_conn = (
                    payload.destinationConnectionId
                    if payload.destinationConnectionId is not None
                    else existing.destinationConnectionId
                )
                next_dst_obj = (
                    payload.destinationObjectKey
                    if payload.destinationObjectKey is not None
                    else existing.destinationObjectKey
                )
                next_mapping = (
                    payload.mappingId if payload.mappingId is not None else existing.mappingId
                )
                next_sync_mode = (
                    payload.syncMode if payload.syncMode is not None else existing.syncMode
                )
                next_sync_cfg = (
                    payload.syncConfig if payload.syncConfig is not None else existing.syncConfig
                )
                next_write_strategy = (
                    payload.writeStrategy
                    if payload.writeStrategy is not None
                    else existing.writeStrategy
                )
                next_write_cfg = (
                    payload.writeConfig if payload.writeConfig is not None else existing.writeConfig
                )

                try:
                    validate_pipeline_configuration_combination(
                        source_connection_id=next_src_conn,
                        source_object_key=next_src_obj,
                        destination_connection_id=next_dst_conn,
                        destination_object_key=next_dst_obj,
                        sync_mode=next_sync_mode,
                        sync_config=next_sync_cfg,
                        write_strategy=next_write_strategy,
                        write_config=next_write_cfg,
                    )
                except ValueError as exc:
                    raise DatabaseConstraintError(str(exc)) from exc

                # Disabled pipelines remain disabled when edited; active pipelines reset to draft.
                if existing.isEnabled:
                    next_status: PipelineStatus = "draft"
                    next_enabled = True
                else:
                    next_status = "disabled"
                    next_enabled = False

                upd_cur = await active_conn.execute(
                    _UPDATE_PIPELINE_SQL,
                    (
                        next_name,
                        next_desc,
                        str(next_src_conn),
                        next_src_obj,
                        str(next_dst_conn),
                        next_dst_obj,
                        str(next_mapping),
                        next_sync_mode,
                        Jsonb(next_sync_cfg.model_dump(mode="json")),
                        next_write_strategy,
                        Jsonb(next_write_cfg.model_dump(mode="json")),
                        next_status,
                        next_enabled,
                        pipeline_id,
                        existing.pipelineVersion,
                    ),
                )
                updated_row = await upd_cur.fetchone()
                if updated_row is None:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                return _row_to_pipeline(updated_row)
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
        expected_version: int | None = None,
        conn: Any | None = None,
    ) -> PipelineResponse | None:
        """Enable (returning disabled -> draft) or disable a pipeline atomically."""

        async def _run(active_conn: Any) -> PipelineResponse | None:
            try:
                lock_cur = await active_conn.execute(
                    _SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL,
                    (pipeline_id,),
                )
                row = await lock_cur.fetchone()
                if row is None:
                    return None
                existing = _row_to_pipeline(row)
                if existing.status == "archived":
                    raise DatabaseConflictError(
                        "Archived pipelines cannot be enabled or disabled.",
                        error_code="ARCHIVED_PIPELINE",
                    )
                if expected_version is not None and existing.pipelineVersion != expected_version:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )

                if enabled:
                    # Re-enabling a disabled pipeline forces re-validation ('draft').
                    next_status: PipelineStatus = (
                        "draft" if existing.status == "disabled" else existing.status
                    )
                    keep_validation = existing.status != "disabled"
                else:
                    next_status = "disabled"
                    keep_validation = True

                cur = await active_conn.execute(
                    _SET_ENABLED_SQL,
                    (
                        next_status,
                        enabled,
                        keep_validation,
                        keep_validation,
                        keep_validation,
                        keep_validation,
                        pipeline_id,
                        existing.pipelineVersion,
                    ),
                )
                updated = await cur.fetchone()
                if updated is None:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                return _row_to_pipeline(updated)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def archive(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
        conn: Any | None = None,
    ) -> PipelineResponse | None:
        """Retire a pipeline permanently to archived state."""

        async def _run(active_conn: Any) -> PipelineResponse | None:
            try:
                lock_cur = await active_conn.execute(
                    _SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL,
                    (pipeline_id,),
                )
                row = await lock_cur.fetchone()
                if row is None:
                    return None
                existing = _row_to_pipeline(row)
                if expected_version is not None and existing.pipelineVersion != expected_version:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                if existing.status == "archived":
                    raise DatabaseConflictError(
                        "Pipeline is already archived.",
                        error_code="ARCHIVED_PIPELINE",
                    )

                cur = await active_conn.execute(
                    _ARCHIVE_PIPELINE_SQL,
                    (pipeline_id, existing.pipelineVersion),
                )
                updated = await cur.fetchone()
                if updated is None:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                return _row_to_pipeline(updated)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def update_validation_outcome(
        self,
        pipeline_id: str,
        *,
        status: Literal["ready", "invalid", "disabled"],
        validation_summary: PipelineValidationSummary,
        expected_pipeline_version: int | None = None,
        validated_mapping_version: int | None = None,
        validated_source_fingerprint: str | None = None,
        validated_destination_fingerprint: str | None = None,
        conn: Any | None = None,
    ) -> PipelineResponse | None:
        """Persist pipeline validation outcome atomically without incrementing version."""

        async def _run(active_conn: Any) -> PipelineResponse | None:
            try:
                lock_cur = await active_conn.execute(
                    _SELECT_PIPELINE_BY_ID_FOR_UPDATE_SQL,
                    (pipeline_id,),
                )
                row = await lock_cur.fetchone()
                if row is None:
                    return None
                existing = _row_to_pipeline(row)
                if existing.status == "archived":
                    raise DatabaseConflictError(
                        "Archived pipelines cannot be validated.",
                        error_code="ARCHIVED_PIPELINE",
                    )
                if (
                    expected_pipeline_version is not None
                    and existing.pipelineVersion != expected_pipeline_version
                ):
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently during validation.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                if not existing.isEnabled and status == "ready":
                    raise DatabaseConstraintError("Disabled pipeline cannot be marked ready.")

                cur = await active_conn.execute(
                    _UPDATE_VALIDATION_SQL,
                    (
                        status,
                        validated_mapping_version,
                        validated_source_fingerprint,
                        validated_destination_fingerprint,
                        Jsonb(validation_summary.model_dump(mode="json")),
                        pipeline_id,
                        expected_pipeline_version,
                        expected_pipeline_version,
                    ),
                )
                updated = await cur.fetchone()
                if updated is None:
                    raise DatabaseConflictError(
                        "Pipeline was modified concurrently during validation.",
                        error_code="PIPELINE_VERSION_CONFLICT",
                    )
                return _row_to_pipeline(updated)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)

    async def count_by_connection_id(
        self,
        connection_id: str,
        *,
        conn: Any | None = None,
    ) -> int:
        """Return how many pipelines reference `connection_id`."""

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(
                    _COUNT_BY_CONNECTION_SQL,
                    (connection_id, connection_id),
                )
                row = await cur.fetchone()
                return int(row[0]) if row is not None else 0
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def count_by_mapping_id(
        self,
        mapping_id: str,
        *,
        conn: Any | None = None,
    ) -> int:
        """Return how many pipelines reference `mapping_id`."""

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(_COUNT_BY_MAPPING_SQL, (mapping_id,))
                row = await cur.fetchone()
                return int(row[0]) if row is not None else 0
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.connection() as pooled_conn:
            return await _run(pooled_conn)

    async def reset_ready_status_for_mapping(
        self,
        mapping_id: str,
        *,
        conn: Any | None = None,
    ) -> int:
        """Downgrade ready pipelines referencing a modified/invalidated mapping back to draft."""

        async def _run(active_conn: Any) -> int:
            try:
                cur = await active_conn.execute(_RESET_READY_BY_MAPPING_SQL, (mapping_id,))
                return int(cur.rowcount or 0)
            except DatabaseError:
                raise
            except Exception as exc:
                raise translate_db_error(exc) from exc

        if conn is not None:
            return await _run(conn)
        async with self.transaction() as tx_conn:
            return await _run(tx_conn)
