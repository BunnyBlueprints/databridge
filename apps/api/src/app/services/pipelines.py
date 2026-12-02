"""Business logic, validation orchestration, and enrichment for DataBridge pipelines."""

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import status

from app.repositories.connections import ConnectionRecord, ConnectionRepository
from app.repositories.cursors import PipelineCursorRecord, PipelineCursorRepository
from app.repositories.mappings import MappingRepository
from app.repositories.pipelines import PipelineRepository
from app.repositories.schemas import SchemaRepository
from app.repositories.sync_runs import GLOBAL_ADMISSION_LOCK_KEY, SyncRunRepository
from app.schemas.connections import ConnectionApiError
from app.schemas.mappings import MappingResponse
from app.schemas.pipelines import (
    ConnectorCapabilityListResponse,
    PipelineConnectionSummary,
    PipelineCreate,
    PipelineCursorStateResponse,
    PipelineCursorSummary,
    PipelineDriftStatus,
    PipelineListResponse,
    PipelineMappingSummary,
    PipelineResponse,
    PipelineStatus,
    PipelineUpdate,
    PipelineValidationResponse,
)
from app.schemas.schemas import DiscoveredSchemaResponse, SchemaObjectResponse
from app.services.connector_capabilities import (
    ConnectorCapabilityRegistry,
    get_connector_capability_registry,
)
from app.services.execution.cursor import compute_cursor_config_fingerprint
from app.services.pipeline_validation import (
    PipelineValidationEvaluation,
    evaluate_pipeline_configuration,
)

logger = logging.getLogger("databridge.api")


def _parse_pipeline_uuid(pipeline_id: str) -> str:
    try:
        return str(uuid.UUID(pipeline_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="PIPELINE_NOT_FOUND",
            message="Pipeline not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


def _parse_filter_uuid(raw_id: str | None, label: str) -> str | None:
    if raw_id is None:
        return None
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="INVALID_PIPELINE_CONFIG",
            message=f"{label} must be a valid UUID.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc


def _to_connection_summary(record: ConnectionRecord | None) -> PipelineConnectionSummary | None:
    if record is None:
        return None
    return PipelineConnectionSummary(
        id=uuid.UUID(record.id),
        name=record.name,
        connectorType=record.connector_type,
        status=record.status,
    )


def _to_mapping_summary(mapping: MappingResponse | None) -> PipelineMappingSummary | None:
    if mapping is None:
        return None
    return PipelineMappingSummary(
        id=mapping.id,
        name=mapping.name,
        status=mapping.status,
        mappingVersion=mapping.mappingVersion,
        sourceObjectKey=mapping.sourceObjectKey,
        destinationObjectKey=mapping.destinationObjectKey,
        sourceSchemaFingerprint=mapping.sourceSchemaFingerprint,
        destinationSchemaFingerprint=mapping.destinationSchemaFingerprint,
        ruleCount=len(mapping.rules),
    )


def _compute_drift_status(
    pipeline: PipelineResponse,
    *,
    mapping: MappingResponse | None,
    source_schema: DiscoveredSchemaResponse | None,
    destination_schema: DiscoveredSchemaResponse | None,
) -> PipelineDriftStatus:
    cur_src_fp = source_schema.schemaFingerprint if source_schema is not None else None
    cur_dst_fp = destination_schema.schemaFingerprint if destination_schema is not None else None

    source_drift = False
    if cur_src_fp is not None:
        if (
            pipeline.lastValidatedSourceFingerprint is not None
            and pipeline.lastValidatedSourceFingerprint != cur_src_fp
        ):
            source_drift = True
        elif (
            mapping is not None
            and mapping.sourceSchemaFingerprint is not None
            and mapping.sourceSchemaFingerprint != cur_src_fp
        ):
            source_drift = True

    dest_drift = False
    if cur_dst_fp is not None:
        if (
            pipeline.lastValidatedDestinationFingerprint is not None
            and pipeline.lastValidatedDestinationFingerprint != cur_dst_fp
        ):
            dest_drift = True
        elif (
            mapping is not None
            and mapping.destinationSchemaFingerprint is not None
            and mapping.destinationSchemaFingerprint != cur_dst_fp
        ):
            dest_drift = True

    mapping_changed = (
        mapping is not None
        and pipeline.lastValidatedMappingVersion is not None
        and mapping.mappingVersion != pipeline.lastValidatedMappingVersion
    )
    has_drift = source_drift or dest_drift
    requires_revalidation = (
        pipeline.status != "ready"
        or has_drift
        or mapping_changed
        or (mapping is not None and mapping.status != "valid")
    )
    return PipelineDriftStatus(
        hasSchemaDrift=has_drift,
        sourceDriftDetected=source_drift,
        destinationDriftDetected=dest_drift,
        mappingVersionChanged=mapping_changed,
        requiresRevalidation=requires_revalidation,
        currentSourceFingerprint=cur_src_fp,
        currentDestinationFingerprint=cur_dst_fp,
    )


def _build_cursor_summary(
    pipeline: PipelineResponse,
    stored: PipelineCursorRecord | None,
) -> PipelineCursorSummary | None:
    if stored is None:
        if (
            pipeline.syncMode == "incremental"
            and pipeline.syncConfig.cursorFieldPath
            and pipeline.syncConfig.cursorStrategy
        ):
            return PipelineCursorSummary(
                hasCursorState=False,
                cursorFieldPath=pipeline.syncConfig.cursorFieldPath,
                cursorStrategy=pipeline.syncConfig.cursorStrategy,
                cursorCanonicalType=None,
                lastCommittedCursor=None,
                cursorConfigMatchesPipeline=True,
                pipelineVersion=pipeline.pipelineVersion,
                stateVersion=1,
                lastRunId=None,
                resetCount=0,
                lastResetAt=None,
                lastCommittedAt=None,
                updatedAt=None,
            )
        return None

    current_fp = compute_cursor_config_fingerprint(pipeline)
    matches = pipeline.syncMode == "incremental" and stored.cursor_config_fingerprint == current_fp
    return PipelineCursorSummary(
        hasCursorState=stored.last_committed_cursor is not None,
        cursorFieldPath=stored.cursor_field_path,
        cursorStrategy=stored.cursor_strategy,
        cursorCanonicalType=stored.cursor_canonical_type,
        lastCommittedCursor=stored.last_committed_cursor,
        cursorConfigMatchesPipeline=matches,
        pipelineVersion=stored.pipeline_version,
        stateVersion=stored.state_version,
        lastRunId=uuid.UUID(stored.last_run_id) if stored.last_run_id is not None else None,
        resetCount=stored.reset_count,
        lastResetAt=stored.last_reset_at,
        lastCommittedAt=stored.last_committed_at,
        updatedAt=stored.updated_at,
    )


@dataclass(frozen=True)
class _LoadedPipelineMetadata:
    source_connection: ConnectionRecord | None
    destination_connection: ConnectionRecord | None
    source_schema: DiscoveredSchemaResponse | None
    destination_schema: DiscoveredSchemaResponse | None
    source_object: SchemaObjectResponse | None
    destination_object: SchemaObjectResponse | None
    mapping: MappingResponse | None


class PipelineService:
    """Orchestrates pipeline CRUD, authoritative validation, enable/disable, and archival."""

    def __init__(
        self,
        *,
        connection_repo: ConnectionRepository,
        schema_repo: SchemaRepository,
        mapping_repo: MappingRepository,
        pipeline_repo: PipelineRepository,
        cursor_repo: PipelineCursorRepository | None = None,
        sync_run_repo: SyncRunRepository | None = None,
        schedule_repo: Any | None = None,
        capability_registry: ConnectorCapabilityRegistry | None = None,
    ) -> None:
        self._connection_repo = connection_repo
        self._schema_repo = schema_repo
        self._mapping_repo = mapping_repo
        self._pipeline_repo = pipeline_repo
        self._cursor_repo = cursor_repo
        self._sync_run_repo = sync_run_repo
        self._schedule_repo = schedule_repo
        self._capability_registry = capability_registry or get_connector_capability_registry()

    def list_capabilities(self) -> ConnectorCapabilityListResponse:
        """Return central connector capability descriptors."""
        return self._capability_registry.list_all()

    async def create_pipeline(self, payload: PipelineCreate) -> PipelineResponse:
        """Verify connection/mapping references and persist a new draft pipeline."""
        await self._verify_endpoint_references(
            source_connection_id=str(payload.sourceConnectionId),
            source_object_key=payload.sourceObjectKey,
            destination_connection_id=str(payload.destinationConnectionId),
            destination_object_key=payload.destinationObjectKey,
            mapping_id=str(payload.mappingId),
        )
        created = await self._pipeline_repo.create(payload)
        enriched = await self._enrich_one(created)
        logger.info(
            "Pipeline created: id=%s version=%d sync_mode=%s write_strategy=%s",
            enriched.id,
            enriched.pipelineVersion,
            enriched.syncMode,
            enriched.writeStrategy,
        )
        return enriched

    async def get_pipeline(self, pipeline_id: str) -> PipelineResponse:
        """Return one enriched pipeline configuration or 404."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._pipeline_repo.get_by_id(canonical_id)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return await self._enrich_one(pipeline)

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
    ) -> PipelineListResponse:
        """List and filter enriched pipelines with pagination."""
        src_filter = _parse_filter_uuid(source_connection_id, "sourceConnectionId")
        dst_filter = _parse_filter_uuid(destination_connection_id, "destinationConnectionId")
        map_filter = _parse_filter_uuid(mapping_id, "mappingId")
        items, total = await self._pipeline_repo.list_pipelines(
            source_connection_id=src_filter,
            destination_connection_id=dst_filter,
            mapping_id=map_filter,
            status_filter=status_filter,
            is_enabled=is_enabled,
            include_archived=include_archived,
            search_query=search_query,
            limit=limit,
            offset=offset,
        )
        enriched_items = await self._enrich_many(items)
        return PipelineListResponse(
            items=enriched_items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def update_pipeline(self, pipeline_id: str, payload: PipelineUpdate) -> PipelineResponse:
        """Apply partial update with optimistic locking and reference checks."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        existing = await self._pipeline_repo.get_by_id(canonical_id)
        if existing is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if existing.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot be modified.",
                http_status=status.HTTP_409_CONFLICT,
            )

        eff_src_conn = (
            payload.sourceConnectionId
            if payload.sourceConnectionId is not None
            else existing.sourceConnectionId
        )
        eff_src_obj = (
            payload.sourceObjectKey
            if payload.sourceObjectKey is not None
            else existing.sourceObjectKey
        )
        eff_dst_conn = (
            payload.destinationConnectionId
            if payload.destinationConnectionId is not None
            else existing.destinationConnectionId
        )
        eff_dst_obj = (
            payload.destinationObjectKey
            if payload.destinationObjectKey is not None
            else existing.destinationObjectKey
        )
        eff_mapping_id = payload.mappingId if payload.mappingId is not None else existing.mappingId

        references_changed = (
            eff_src_conn != existing.sourceConnectionId
            or eff_src_obj != existing.sourceObjectKey
            or eff_dst_conn != existing.destinationConnectionId
            or eff_dst_obj != existing.destinationObjectKey
            or eff_mapping_id != existing.mappingId
        )
        if references_changed:
            await self._verify_endpoint_references(
                source_connection_id=str(eff_src_conn),
                source_object_key=eff_src_obj,
                destination_connection_id=str(eff_dst_conn),
                destination_object_key=eff_dst_obj,
                mapping_id=str(eff_mapping_id),
            )

        updated = await self._pipeline_repo.update(canonical_id, payload)
        if updated is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        enriched = await self._enrich_one(updated)
        logger.info(
            "Pipeline updated: id=%s version=%d status=%s",
            enriched.id,
            enriched.pipelineVersion,
            enriched.status,
        )
        return enriched

    async def validate_pipeline(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
    ) -> PipelineValidationResponse:
        """Authoritatively validate pipeline configuration and persist summary atomically."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        existing = await self._pipeline_repo.get_by_id(canonical_id)
        if existing is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if existing.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot be validated.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if expected_version is not None and existing.pipelineVersion != expected_version:
            raise ConnectionApiError(
                error_code="PIPELINE_VERSION_CONFLICT",
                message="Pipeline was modified concurrently; reload the latest version.",
                http_status=status.HTTP_409_CONFLICT,
            )

        evaluation = await self._evaluate_saved_pipeline(existing)
        if not existing.isEnabled:
            next_status: PipelineStatus = "disabled"
        elif evaluation.summary.isValid:
            next_status = "ready"
        else:
            next_status = "invalid"

        updated = await self._pipeline_repo.update_validation_outcome(
            canonical_id,
            status=next_status,  # type: ignore[arg-type]
            validation_summary=evaluation.summary,
            expected_pipeline_version=existing.pipelineVersion,
            validated_mapping_version=evaluation.validated_mapping_version,
            validated_source_fingerprint=evaluation.validated_source_fingerprint,
            validated_destination_fingerprint=evaluation.validated_destination_fingerprint,
        )
        if updated is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        logger.info(
            "Pipeline validated: id=%s version=%d status=%s errors=%d warnings=%d",
            updated.id,
            updated.pipelineVersion,
            updated.status,
            evaluation.summary.errorCount,
            evaluation.summary.warningCount,
        )
        return PipelineValidationResponse(
            pipelineId=updated.id,
            pipelineVersion=updated.pipelineVersion,
            status=updated.status,
            validationSummary=evaluation.summary,
        )

    async def enable_pipeline(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
    ) -> PipelineResponse:
        """Enable a pipeline strictly after verifying validation succeeds."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        existing = await self._pipeline_repo.get_by_id(canonical_id)
        if existing is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if existing.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Archived pipelines cannot be enabled.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if expected_version is not None and existing.pipelineVersion != expected_version:
            raise ConnectionApiError(
                error_code="PIPELINE_VERSION_CONFLICT",
                message="Pipeline was modified concurrently; reload the latest version.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if existing.status == "invalid":
            raise ConnectionApiError(
                error_code="INVALID_PIPELINE_CONFIG",
                message=(
                    "An invalid pipeline cannot be enabled until configuration issues are fixed "
                    "and validation passes."
                ),
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

        evaluation = await self._evaluate_saved_pipeline(existing)
        if not evaluation.summary.isValid:
            next_failure_status = "disabled" if not existing.isEnabled else "invalid"
            await self._pipeline_repo.update_validation_outcome(
                canonical_id,
                status=next_failure_status,  # type: ignore[arg-type]
                validation_summary=evaluation.summary,
                expected_pipeline_version=existing.pipelineVersion,
                validated_mapping_version=evaluation.validated_mapping_version,
                validated_source_fingerprint=evaluation.validated_source_fingerprint,
                validated_destination_fingerprint=evaluation.validated_destination_fingerprint,
            )
            first_error = next(
                (issue.message for issue in evaluation.summary.issues if issue.severity == "error"),
                "Configuration validation failed.",
            )
            raise ConnectionApiError(
                error_code="INVALID_PIPELINE_CONFIG",
                message=f"Pipeline cannot be enabled: {first_error}",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

        updated = await self._pipeline_repo.set_enabled(
            canonical_id,
            enabled=True,
            expected_version=existing.pipelineVersion,
        )
        if updated is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return await self._enrich_one(updated)

    async def disable_pipeline(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
    ) -> PipelineResponse:
        """Disable a pipeline cleanly under global admission lock coordination."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        db_mgr = getattr(self._pipeline_repo, "_db", None)
        if db_mgr is not None and getattr(db_mgr, "is_open", False):
            async with self._pipeline_repo.transaction() as tx_conn:
                await tx_conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (GLOBAL_ADMISSION_LOCK_KEY,),
                )
                updated = await self._pipeline_repo.set_enabled(
                    canonical_id,
                    enabled=False,
                    expected_version=expected_version,
                    conn=tx_conn,
                )
        else:
            updated = await self._pipeline_repo.set_enabled(
                canonical_id,
                enabled=False,
                expected_version=expected_version,
            )
        if updated is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return await self._enrich_one(updated)

    async def archive_pipeline(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
    ) -> PipelineResponse:
        """Retire a pipeline into immutable archived state and auto-disable its schedule."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        db_mgr = getattr(self._pipeline_repo, "_db", None)
        if db_mgr is not None and getattr(db_mgr, "is_open", False):
            async with self._pipeline_repo.transaction() as tx_conn:
                await tx_conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (GLOBAL_ADMISSION_LOCK_KEY,),
                )
                archived = await self._pipeline_repo.archive(
                    canonical_id,
                    expected_version=expected_version,
                    conn=tx_conn,
                )
                if archived is None:
                    raise ConnectionApiError(
                        error_code="PIPELINE_NOT_FOUND",
                        message="Pipeline not found.",
                        http_status=status.HTTP_404_NOT_FOUND,
                    )
                if self._schedule_repo is not None:
                    await self._schedule_repo.disable_by_pipeline_id(canonical_id, conn=tx_conn)
        else:
            archived = await self._pipeline_repo.archive(
                canonical_id,
                expected_version=expected_version,
            )
            if archived is None:
                raise ConnectionApiError(
                    error_code="PIPELINE_NOT_FOUND",
                    message="Pipeline not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            if self._schedule_repo is not None:
                await self._schedule_repo.disable_by_pipeline_id(canonical_id)
        return await self._enrich_one(archived)

    async def get_cursor_state(self, pipeline_id: str) -> PipelineCursorStateResponse:
        """Inspect persisted incremental cursor state for a saved pipeline."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._pipeline_repo.get_by_id(canonical_id)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        stored = (
            await self._cursor_repo.get_by_pipeline_id(canonical_id)
            if self._cursor_repo is not None
            else None
        )
        return PipelineCursorStateResponse(
            pipelineId=pipeline.id,
            syncMode=pipeline.syncMode,
            cursorConfigFingerprint=(
                compute_cursor_config_fingerprint(pipeline)
                if pipeline.syncMode == "incremental"
                else None
            ),
            cursorState=_build_cursor_summary(pipeline, stored),
        )

    async def reset_cursor_state(
        self,
        pipeline_id: str,
        *,
        expected_version: int | None = None,
        reason: str | None = None,
    ) -> PipelineCursorStateResponse:
        """Clear committed incremental cursor deliberately with conflict & lifecycle guards."""
        canonical_id = _parse_pipeline_uuid(pipeline_id)
        pipeline = await self._pipeline_repo.get_by_id(canonical_id)
        if pipeline is None:
            raise ConnectionApiError(
                error_code="PIPELINE_NOT_FOUND",
                message="Pipeline not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if pipeline.status == "archived":
            raise ConnectionApiError(
                error_code="ARCHIVED_PIPELINE",
                message="Cannot reset cursor state on an archived pipeline.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if expected_version is not None and expected_version != pipeline.pipelineVersion:
            raise ConnectionApiError(
                error_code="PIPELINE_VERSION_CONFLICT",
                message="Pipeline version mismatch; reload the latest definition before reset.",
                http_status=status.HTTP_409_CONFLICT,
            )
        if pipeline.syncMode != "incremental":
            raise ConnectionApiError(
                error_code="INVALID_PIPELINE_CONFIG",
                message="Only incremental pipelines maintain resettable cursor state.",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )
        if self._sync_run_repo is not None:
            recent_runs, _ = await self._sync_run_repo.list_by_pipeline(
                canonical_id,
                limit=5,
                offset=0,
            )
            if any(run.status in ("pending", "running") for run in recent_runs):
                raise ConnectionApiError(
                    error_code="PIPELINE_RUN_ALREADY_ACTIVE",
                    message="Cannot reset incremental cursor while an execution run is active.",
                    http_status=status.HTTP_409_CONFLICT,
                )

        if self._cursor_repo is None:
            raise ConnectionApiError(
                error_code="DATABASE_UNAVAILABLE",
                message="Cursor persistence repository is unavailable.",
                http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        src_obj = await self._schema_repo.get_object_by_key(
            str(pipeline.sourceConnectionId),
            pipeline.sourceObjectKey,
        )
        cursor_path = pipeline.syncConfig.cursorFieldPath or ""
        cursor_strategy = pipeline.syncConfig.cursorStrategy or "timestamp"
        cursor_canonical_type = "datetime" if cursor_strategy == "timestamp" else "integer"
        if src_obj is not None:
            match_field = next(
                (f for f in src_obj.fields if f.fieldPath == cursor_path),
                None,
            )
            if match_field is not None and match_field.canonicalType in (
                "datetime",
                "date",
                "integer",
                "number",
            ):
                cursor_canonical_type = match_field.canonicalType

        current_fp = compute_cursor_config_fingerprint(pipeline)
        reset_rec = await self._cursor_repo.reset_cursor(
            pipeline_id=canonical_id,
            cursor_field_path=cursor_path,
            cursor_strategy=cursor_strategy,
            cursor_canonical_type=cursor_canonical_type,
            cursor_config_fingerprint=current_fp,
            pipeline_version=pipeline.pipelineVersion,
        )
        logger.info(
            "Incremental cursor reset: pipeline_id=%s reset_count=%s reason_provided=%s",
            pipeline.id,
            reset_rec.reset_count if reset_rec is not None else 0,
            bool(reason),
        )
        return PipelineCursorStateResponse(
            pipelineId=pipeline.id,
            syncMode=pipeline.syncMode,
            cursorConfigFingerprint=current_fp,
            cursorState=_build_cursor_summary(pipeline, reset_rec),
        )

    async def _verify_endpoint_references(
        self,
        *,
        source_connection_id: str,
        source_object_key: str,
        destination_connection_id: str,
        destination_object_key: str,
        mapping_id: str,
    ) -> None:
        if await self._connection_repo.get_by_id(source_connection_id) is None:
            raise ConnectionApiError(
                error_code="CONNECTION_NOT_FOUND",
                message="Source connection not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if await self._connection_repo.get_by_id(destination_connection_id) is None:
            raise ConnectionApiError(
                error_code="CONNECTION_NOT_FOUND",
                message="Destination connection not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        mapping = await self._mapping_repo.get_by_id(mapping_id)
        if mapping is None:
            raise ConnectionApiError(
                error_code="MAPPING_NOT_FOUND",
                message="Referenced mapping not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if (
            str(mapping.sourceConnectionId) != source_connection_id
            or mapping.sourceObjectKey != source_object_key
            or str(mapping.destinationConnectionId) != destination_connection_id
            or mapping.destinationObjectKey != destination_object_key
        ):
            raise ConnectionApiError(
                error_code="MAPPING_PIPELINE_MISMATCH",
                message=(
                    "Selected mapping connections or object keys do not match the pipeline "
                    "endpoints."
                ),
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

    async def _load_validation_metadata(
        self,
        pipeline: PipelineResponse,
    ) -> _LoadedPipelineMetadata:
        src_conn_id = str(pipeline.sourceConnectionId)
        dst_conn_id = str(pipeline.destinationConnectionId)

        source_connection = await self._connection_repo.get_by_id(src_conn_id)
        destination_connection = await self._connection_repo.get_by_id(dst_conn_id)

        source_schema = await self._schema_repo.get_latest_by_connection_id(
            src_conn_id,
            include_objects=False,
        )
        destination_schema = await self._schema_repo.get_latest_by_connection_id(
            dst_conn_id,
            include_objects=False,
        )
        source_object = (
            await self._schema_repo.get_object_by_key(src_conn_id, pipeline.sourceObjectKey)
            if source_schema is not None
            else None
        )
        destination_object = (
            await self._schema_repo.get_object_by_key(
                dst_conn_id,
                pipeline.destinationObjectKey,
            )
            if destination_schema is not None
            else None
        )
        mapping = await self._mapping_repo.get_by_id(str(pipeline.mappingId))
        return _LoadedPipelineMetadata(
            source_connection=source_connection,
            destination_connection=destination_connection,
            source_schema=source_schema,
            destination_schema=destination_schema,
            source_object=source_object,
            destination_object=destination_object,
            mapping=mapping,
        )

    async def _evaluate_saved_pipeline(
        self,
        pipeline: PipelineResponse,
    ) -> PipelineValidationEvaluation:
        meta = await self._load_validation_metadata(pipeline)
        return evaluate_pipeline_configuration(
            pipeline=pipeline,
            source_connection=meta.source_connection,
            destination_connection=meta.destination_connection,
            source_schema=meta.source_schema,
            destination_schema=meta.destination_schema,
            source_object=meta.source_object,
            destination_object=meta.destination_object,
            mapping=meta.mapping,
            capability_registry=self._capability_registry,
        )

    async def _enrich_one(self, pipeline: PipelineResponse) -> PipelineResponse:
        enriched = await self._enrich_many([pipeline])
        return enriched[0]

    async def _enrich_many(self, pipelines: list[PipelineResponse]) -> list[PipelineResponse]:
        if not pipelines:
            return []

        conn_cache: dict[str, ConnectionRecord | None] = {}
        schema_cache: dict[str, DiscoveredSchemaResponse | None] = {}
        mapping_cache: dict[str, MappingResponse | None] = {}

        async def _get_conn(conn_id: str) -> ConnectionRecord | None:
            if conn_id not in conn_cache:
                conn_cache[conn_id] = await self._connection_repo.get_by_id(conn_id)
            return conn_cache[conn_id]

        async def _get_schema(conn_id: str) -> DiscoveredSchemaResponse | None:
            if conn_id not in schema_cache:
                schema_cache[conn_id] = await self._schema_repo.get_latest_by_connection_id(
                    conn_id,
                    include_objects=False,
                )
            return schema_cache[conn_id]

        async def _get_mapping(map_id: str) -> MappingResponse | None:
            if map_id not in mapping_cache:
                mapping_cache[map_id] = await self._mapping_repo.get_by_id(map_id)
            return mapping_cache[map_id]

        cursor_map: dict[str, PipelineCursorRecord] = {}
        if self._cursor_repo is not None:
            cursor_map = await self._cursor_repo.get_by_pipeline_ids([str(p.id) for p in pipelines])

        enriched: list[PipelineResponse] = []
        for pipeline in pipelines:
            src_id = str(pipeline.sourceConnectionId)
            dst_id = str(pipeline.destinationConnectionId)
            map_id = str(pipeline.mappingId)

            src_conn = await _get_conn(src_id)
            dst_conn = await _get_conn(dst_id)
            mapping = await _get_mapping(map_id)
            src_schema = await _get_schema(src_id)
            dst_schema = await _get_schema(dst_id)
            cursor_rec = cursor_map.get(str(pipeline.id))

            update_fields: dict[str, Any] = {
                "sourceConnection": _to_connection_summary(src_conn),
                "destinationConnection": _to_connection_summary(dst_conn),
                "mapping": _to_mapping_summary(mapping),
                "driftStatus": _compute_drift_status(
                    pipeline,
                    mapping=mapping,
                    source_schema=src_schema,
                    destination_schema=dst_schema,
                ),
                "cursorState": _build_cursor_summary(pipeline, cursor_rec),
            }
            enriched.append(pipeline.model_copy(update=update_fields))
        return enriched
