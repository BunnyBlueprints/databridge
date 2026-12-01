"""Deterministic, side-effect-free validation engine for DataBridge pipeline definitions."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from app.repositories.connections import ConnectionRecord
from app.schemas.mappings import MappingResponse
from app.schemas.pipelines import (
    PipelineResponse,
    PipelineValidationIssue,
    PipelineValidationSummary,
)
from app.schemas.schemas import (
    CanonicalFieldType,
    DiscoveredSchemaResponse,
    SchemaFieldResponse,
    SchemaObjectResponse,
)
from app.services.connector_capabilities import (
    ConnectorCapability,
    ConnectorCapabilityRegistry,
    get_connector_capability_registry,
)
from app.services.mapping_validation import validate_mapping_definition

_TIMESTAMP_COMPATIBLE_TYPES: frozenset[CanonicalFieldType] = frozenset({"datetime", "date"})
_MONOTONIC_COMPATIBLE_TYPES: frozenset[CanonicalFieldType] = frozenset({"integer", "number"})


@dataclass(frozen=True)
class PipelineValidationEvaluation:
    """Computed pipeline validation summary plus validated snapshot references."""

    summary: PipelineValidationSummary
    validated_mapping_version: int | None
    validated_source_fingerprint: str | None
    validated_destination_fingerprint: str | None


def _is_valid_timestamp_cursor_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    normalized = f"{candidate[:-1]}+00:00" if candidate.endswith("Z") else candidate
    try:
        datetime.fromisoformat(normalized)
        return True
    except ValueError:
        try:
            date.fromisoformat(candidate)
            return True
        except ValueError:
            return False


def _is_valid_monotonic_cursor_value(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _is_unique_conflict_field(field: SchemaFieldResponse, *, connector_type: str) -> bool:
    if field.primaryKey or field.uniqueKey:
        return True
    return connector_type == "MongoDB" and field.fieldPath == "_id"


def _has_unique_destination_key(obj: SchemaObjectResponse, *, connector_type: str) -> bool:
    return any(_is_unique_conflict_field(f, connector_type=connector_type) for f in obj.fields)


def _validate_connections_and_capabilities(
    pipeline: PipelineResponse,
    *,
    source_connection: ConnectionRecord | None,
    destination_connection: ConnectionRecord | None,
    registry: ConnectorCapabilityRegistry,
    issues: list[PipelineValidationIssue],
) -> tuple[ConnectorCapability | None, ConnectorCapability | None]:
    if (
        pipeline.sourceConnectionId == pipeline.destinationConnectionId
        and pipeline.sourceObjectKey == pipeline.destinationObjectKey
    ):
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="SELF_TARGET_PIPELINE",
                message=(
                    "Source and destination cannot target the exact same connection and object."
                ),
                fieldPath="destinationObjectKey",
            )
        )

    src_cap: ConnectorCapability | None = None
    if source_connection is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="SOURCE_CONNECTION_NOT_FOUND",
                message="Referenced source connection no longer exists.",
                fieldPath="sourceConnectionId",
            )
        )
    else:
        src_cap = registry.get(source_connection.connector_type)
        if src_cap is None:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="UNSUPPORTED_SOURCE_CONNECTOR",
                    message=(
                        f"Connector type '{source_connection.connector_type}' is not supported."
                    ),
                    fieldPath="sourceConnectionId",
                )
            )
        elif not src_cap.canExtractData:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="CONNECTOR_READ_UNSUPPORTED",
                    message=(
                        f"{source_connection.connector_type} sources cannot be extracted in "
                        "persistent pipelines because uploaded file contents are not persisted."
                    ),
                    fieldPath="sourceConnectionId",
                )
            )
        if source_connection.status == "Error":
            issues.append(
                PipelineValidationIssue(
                    severity="warning",
                    code="CONNECTION_NOT_VERIFIED",
                    message=(
                        f"Source connection '{source_connection.name}' last test failed; verify "
                        "connectivity before execution."
                    ),
                    fieldPath="sourceConnectionId",
                )
            )

    dst_cap: ConnectorCapability | None = None
    if destination_connection is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="DESTINATION_CONNECTION_NOT_FOUND",
                message="Referenced destination connection no longer exists.",
                fieldPath="destinationConnectionId",
            )
        )
    else:
        dst_cap = registry.get(destination_connection.connector_type)
        if dst_cap is None:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="UNSUPPORTED_DESTINATION_CONNECTOR",
                    message=(
                        f"Connector type '{destination_connection.connector_type}' is not "
                        "supported."
                    ),
                    fieldPath="destinationConnectionId",
                )
            )
        elif not dst_cap.canWriteData:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="CONNECTOR_WRITE_UNSUPPORTED",
                    message=(
                        f"{destination_connection.connector_type} cannot be used as a pipeline "
                        "destination; supported writable destinations are PostgreSQL, MySQL, and "
                        "MongoDB."
                    ),
                    fieldPath="destinationConnectionId",
                )
            )
        if destination_connection.status == "Error":
            issues.append(
                PipelineValidationIssue(
                    severity="warning",
                    code="CONNECTION_NOT_VERIFIED",
                    message=(
                        f"Destination connection '{destination_connection.name}' last test failed; "
                        "verify connectivity before execution."
                    ),
                    fieldPath="destinationConnectionId",
                )
            )

    return src_cap, dst_cap


def _validate_objects_and_mapping(
    pipeline: PipelineResponse,
    *,
    source_schema: DiscoveredSchemaResponse | None,
    destination_schema: DiscoveredSchemaResponse | None,
    source_object: SchemaObjectResponse | None,
    destination_object: SchemaObjectResponse | None,
    destination_connection: ConnectionRecord | None,
    dst_cap: ConnectorCapability | None,
    mapping: MappingResponse | None,
    issues: list[PipelineValidationIssue],
    validated_at: datetime,
) -> set[str]:
    if source_schema is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="SOURCE_SCHEMA_NOT_DISCOVERED",
                message="Source connection schema has not been discovered yet.",
                fieldPath="sourceObjectKey",
            )
        )
    elif source_object is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="SOURCE_OBJECT_NOT_FOUND",
                message=(
                    f"Source object '{pipeline.sourceObjectKey}' does not exist in the latest "
                    "discovered schema."
                ),
                fieldPath="sourceObjectKey",
            )
        )

    if destination_schema is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="DESTINATION_SCHEMA_NOT_DISCOVERED",
                message="Destination connection schema has not been discovered yet.",
                fieldPath="destinationObjectKey",
            )
        )
    elif destination_object is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="DESTINATION_OBJECT_NOT_FOUND",
                message=(
                    f"Destination object '{pipeline.destinationObjectKey}' does not exist in the "
                    "latest discovered schema."
                ),
                fieldPath="destinationObjectKey",
            )
        )
    elif (
        dst_cap is not None
        and dst_cap.canWriteData
        and destination_object.objectType not in dst_cap.supportedObjectTypesForWrite
    ):
        target_label = destination_connection.connector_type if destination_connection else "target"
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="DESTINATION_OBJECT_READ_ONLY",
                message=(
                    f"Destination object '{pipeline.destinationObjectKey}' has type "
                    f"'{destination_object.objectType}' and is not writable for {target_label}."
                ),
                fieldPath="destinationObjectKey",
            )
        )

    if mapping is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="MAPPING_NOT_FOUND",
                message="Referenced mapping configuration could not be found.",
                fieldPath="mappingId",
            )
        )
        return set()

    mapped_dest_paths = {rule.destinationFieldPath for rule in mapping.rules}

    if (
        mapping.sourceConnectionId != pipeline.sourceConnectionId
        or mapping.sourceObjectKey != pipeline.sourceObjectKey
        or mapping.destinationConnectionId != pipeline.destinationConnectionId
        or mapping.destinationObjectKey != pipeline.destinationObjectKey
    ):
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="MAPPING_PIPELINE_MISMATCH",
                message=(
                    "Selected mapping endpoints or object keys do not match this pipeline's "
                    "source and destination bindings."
                ),
                fieldPath="mappingId",
            )
        )

    if mapping.status != "valid":
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="MAPPING_NOT_VALID",
                message=(
                    f"Mapping '{mapping.name}' currently has status '{mapping.status}' and must "
                    "pass validation before this pipeline can become ready."
                ),
                fieldPath="mappingId",
            )
        )
    elif mapping.validationSummary is None or not mapping.validationSummary.isValid:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="MAPPING_VALIDATION_MISSING",
                message=(
                    f"Mapping '{mapping.name}' does not have a passing validation summary. "
                    "Revalidate it in Mapping Studio first."
                ),
                fieldPath="mappingId",
            )
        )

    if source_schema is not None and (
        mapping.sourceSchemaFingerprint is None
        or mapping.sourceSchemaFingerprint != source_schema.schemaFingerprint
    ):
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="SOURCE_SCHEMA_DRIFT_DETECTED",
                message=(
                    "Source schema has changed since the mapping was last saved or validated. "
                    "Revalidate the mapping in Mapping Studio."
                ),
                fieldPath="mappingId",
            )
        )

    if destination_schema is not None and (
        mapping.destinationSchemaFingerprint is None
        or mapping.destinationSchemaFingerprint != destination_schema.schemaFingerprint
    ):
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="DESTINATION_SCHEMA_DRIFT_DETECTED",
                message=(
                    "Destination schema has changed since the mapping was last saved or validated. "
                    "Revalidate the mapping in Mapping Studio."
                ),
                fieldPath="mappingId",
            )
        )

    if source_schema is not None and destination_schema is not None:
        live_mapping = validate_mapping_definition(
            source_object_key=pipeline.sourceObjectKey,
            destination_object_key=pipeline.destinationObjectKey,
            stored_source_fingerprint=mapping.sourceSchemaFingerprint,
            stored_destination_fingerprint=mapping.destinationSchemaFingerprint,
            rules=mapping.rules,
            source_schema=source_schema,
            destination_schema=destination_schema,
            source_object=source_object,
            destination_object=destination_object,
            validated_at=validated_at,
        )
        if not live_mapping.isValid:
            first_error = next(
                (item for item in live_mapping.issues if item.severity == "error"), None
            )
            detail = f" ({first_error.code}: {first_error.message})" if first_error else ""
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="MAPPING_DEFINITION_INVALID",
                    message=(f"Mapping rules failed live schema verification{detail}."),
                    fieldPath="mappingId",
                )
            )

    return mapped_dest_paths


def _validate_sync_mode(
    pipeline: PipelineResponse,
    *,
    source_object: SchemaObjectResponse | None,
    destination_object: SchemaObjectResponse | None,
    destination_connection: ConnectionRecord | None,
    src_cap: ConnectorCapability | None,
    issues: list[PipelineValidationIssue],
) -> None:
    cfg = pipeline.syncConfig
    if pipeline.syncMode == "full":
        if (
            cfg.cursorFieldPath is not None
            or cfg.cursorStrategy is not None
            or cfg.initialCursorValue is not None
            or cfg.lookbackWindowSeconds != 0
        ):
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INVALID_FULL_SYNC_CONFIG",
                    message=(
                        "Full sync mode must not specify incremental cursor or lookback settings."
                    ),
                    fieldPath="syncConfig",
                )
            )
        return

    # Incremental mode checks
    if cfg.cursorFieldPath is None or cfg.cursorStrategy is None:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="INCREMENTAL_CURSOR_REQUIRED",
                message="Incremental sync mode requires both cursorFieldPath and cursorStrategy.",
                fieldPath="syncConfig.cursorFieldPath",
            )
        )
        return

    if src_cap is not None:
        if cfg.cursorStrategy == "timestamp" and not src_cap.supportsIncrementalTimestamp:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INCREMENTAL_STRATEGY_UNSUPPORTED",
                    message=(
                        f"{src_cap.connectorType} sources do not support incremental timestamp "
                        "cursors."
                    ),
                    fieldPath="syncConfig.cursorStrategy",
                )
            )
        elif cfg.cursorStrategy == "monotonic_id" and not src_cap.supportsIncrementalMonotonicId:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INCREMENTAL_STRATEGY_UNSUPPORTED",
                    message=(
                        f"{src_cap.connectorType} sources do not support incremental monotonic ID "
                        "cursors."
                    ),
                    fieldPath="syncConfig.cursorStrategy",
                )
            )

    if cfg.cursorStrategy == "timestamp":
        has_idempotent_write = pipeline.writeStrategy == "upsert" or (
            pipeline.writeStrategy == "insert_only"
            and pipeline.writeConfig.conflictBehavior == "skip"
            and destination_object is not None
            and destination_connection is not None
            and _has_unique_destination_key(
                destination_object,
                connector_type=destination_connection.connector_type,
            )
        )
        if not has_idempotent_write:
            if cfg.lookbackWindowSeconds > 0:
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="LOOKBACK_REQUIRES_IDEMPOTENT_WRITE",
                        message=(
                            "Incremental sync with lookbackWindowSeconds > 0 requires upsert write "
                            "strategy (or insert_only with conflictBehavior='skip' on a unique "
                            "destination key) to avoid duplicate records."
                        ),
                        fieldPath="writeStrategy",
                    )
                )
            else:
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="TIMESTAMP_TIE_REQUIRES_IDEMPOTENT_WRITE",
                        message=(
                            "Timestamp incremental sync uses inclusive '>=' filtering to avoid "
                            "skipping shared-timestamp records and requires upsert (or insert_only "
                            "with conflictBehavior='skip' on a unique destination key)."
                        ),
                        fieldPath="writeStrategy",
                    )
                )
    elif cfg.lookbackWindowSeconds > 0:
        issues.append(
            PipelineValidationIssue(
                severity="error",
                code="LOOKBACK_UNSUPPORTED_FOR_STRATEGY",
                message="Lookback window is only supported with timestamp cursor strategy.",
                fieldPath="syncConfig.lookbackWindowSeconds",
            )
        )

    if cfg.initialCursorValue is not None:
        if cfg.cursorStrategy == "timestamp" and not _is_valid_timestamp_cursor_value(
            cfg.initialCursorValue
        ):
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INVALID_INITIAL_CURSOR",
                    message=(
                        "Timestamp strategy initialCursorValue must be a valid ISO-8601 date or "
                        "datetime string."
                    ),
                    fieldPath="syncConfig.initialCursorValue",
                )
            )
        elif cfg.cursorStrategy == "monotonic_id" and not _is_valid_monotonic_cursor_value(
            cfg.initialCursorValue
        ):
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INVALID_INITIAL_CURSOR",
                    message="Monotonic ID strategy initialCursorValue must be a finite number.",
                    fieldPath="syncConfig.initialCursorValue",
                )
            )

    if source_object is not None:
        source_field = next(
            (item for item in source_object.fields if item.fieldPath == cfg.cursorFieldPath),
            None,
        )
        if source_field is None:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="CURSOR_FIELD_NOT_FOUND",
                    message=(
                        f"Cursor field '{cfg.cursorFieldPath}' does not exist in source object "
                        f"'{source_object.objectKey}'."
                    ),
                    fieldPath="syncConfig.cursorFieldPath",
                )
            )
        else:
            allowed_types = (
                _TIMESTAMP_COMPATIBLE_TYPES
                if cfg.cursorStrategy == "timestamp"
                else _MONOTONIC_COMPATIBLE_TYPES
            )
            if source_field.canonicalType not in allowed_types:
                allowed_desc = ", ".join(sorted(allowed_types))
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="CURSOR_TYPE_INCOMPATIBLE",
                        message=(
                            f"Cursor field '{source_field.fieldPath}' has canonical type "
                            f"'{source_field.canonicalType}', which is incompatible with "
                            f"'{cfg.cursorStrategy}' strategy (expected: {allowed_desc})."
                        ),
                        fieldPath="syncConfig.cursorFieldPath",
                    )
                )
            if source_field.nullable:
                if cfg.cursorStrategy == "monotonic_id":
                    issues.append(
                        PipelineValidationIssue(
                            severity="error",
                            code="NULLABLE_MONOTONIC_CURSOR_UNSUPPORTED",
                            message=(
                                f"Monotonic ID cursor field '{source_field.fieldPath}' is "
                                "nullable; nullable monotonic ID columns cannot guarantee safe "
                                "ordered progression."
                            ),
                            fieldPath="syncConfig.cursorFieldPath",
                        )
                    )
                else:
                    issues.append(
                        PipelineValidationIssue(
                            severity="warning",
                            code="NULLABLE_CURSOR_FIELD",
                            message=(
                                f"Cursor field '{source_field.fieldPath}' is nullable; rows with "
                                "NULL cursor values are excluded during incremental extraction."
                            ),
                            fieldPath="syncConfig.cursorFieldPath",
                        )
                    )


def _validate_write_strategy(
    pipeline: PipelineResponse,
    *,
    destination_object: SchemaObjectResponse | None,
    destination_connection: ConnectionRecord | None,
    dst_cap: ConnectorCapability | None,
    mapped_dest_paths: set[str],
    has_mapping: bool,
    issues: list[PipelineValidationIssue],
) -> None:
    write_cfg = pipeline.writeConfig
    dst_connector = (
        destination_connection.connector_type if destination_connection is not None else ""
    )

    if pipeline.writeStrategy == "upsert":
        if dst_cap is not None and (not dst_cap.supportsUpsert or not dst_cap.supportsConflictKeys):
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="UPSERT_UNSUPPORTED",
                    message=(
                        f"{dst_cap.connectorType} destinations do not support key-based upsert."
                    ),
                    fieldPath="writeStrategy",
                )
            )
        if not write_cfg.conflictKeyFields:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="CONFLICT_KEY_REQUIRED",
                    message="Upsert write strategy requires at least one conflict key field.",
                    fieldPath="writeConfig.conflictKeyFields",
                )
            )
            return

        if destination_object is not None:
            dest_fields_by_path = {field.fieldPath: field for field in destination_object.fields}
            missing_keys: list[str] = []
            non_unique_keys: list[str] = []
            for key in write_cfg.conflictKeyFields:
                dst_field = dest_fields_by_path.get(key)
                if dst_field is None:
                    missing_keys.append(key)
                elif not _is_unique_conflict_field(dst_field, connector_type=dst_connector):
                    non_unique_keys.append(key)

            if missing_keys:
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="CONFLICT_KEY_NOT_FOUND",
                        message=(
                            "Conflict key field(s) not found in destination object: "
                            f"{', '.join(missing_keys)}."
                        ),
                        fieldPath="writeConfig.conflictKeyFields",
                    )
                )
            elif non_unique_keys:
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="CONFLICT_KEY_NOT_UNIQUE",
                        message=(
                            "Upsert conflict key field(s) must reference a primary key or unique "
                            f"index field on destination: {', '.join(non_unique_keys)}."
                        ),
                        fieldPath="writeConfig.conflictKeyFields",
                    )
                )

        if has_mapping:
            unmapped_keys = [
                key for key in write_cfg.conflictKeyFields if key not in mapped_dest_paths
            ]
            if unmapped_keys:
                issues.append(
                    PipelineValidationIssue(
                        severity="error",
                        code="CONFLICT_KEY_UNMAPPED",
                        message=(
                            "Every upsert conflict key field must be targeted by a mapping rule: "
                            f"{', '.join(unmapped_keys)}."
                        ),
                        fieldPath="writeConfig.conflictKeyFields",
                    )
                )
        return

    if pipeline.writeStrategy == "insert_only":
        if dst_cap is not None and not dst_cap.supportsInsertOnly:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INSERT_ONLY_UNSUPPORTED",
                    message=(
                        f"{dst_cap.connectorType} destinations do not support insert-only writes."
                    ),
                    fieldPath="writeStrategy",
                )
            )
        if write_cfg.conflictKeyFields:
            issues.append(
                PipelineValidationIssue(
                    severity="error",
                    code="INCOMPATIBLE_CONFLICT_KEYS",
                    message="Insert-only write strategy must not specify conflictKeyFields.",
                    fieldPath="writeConfig.conflictKeyFields",
                )
            )
        if destination_object is not None and dst_connector:
            has_unique = _has_unique_destination_key(
                destination_object,
                connector_type=dst_connector,
            )
            if write_cfg.conflictBehavior == "skip" and not has_unique:
                issues.append(
                    PipelineValidationIssue(
                        severity="warning",
                        code="SKIP_CONFLICT_WITHOUT_UNIQUE_KEY",
                        message=(
                            "Destination object has no detected primary or unique key; "
                            "conflictBehavior='skip' cannot prevent duplicates without a unique "
                            "constraint."
                        ),
                        fieldPath="writeConfig.conflictBehavior",
                    )
                )
            elif pipeline.syncMode == "full" and (
                not has_unique or write_cfg.conflictBehavior == "fail"
            ):
                issues.append(
                    PipelineValidationIssue(
                        severity="warning",
                        code="INSERT_ONLY_DUPLICATE_RISK",
                        message=(
                            "Full sync paired with insert-only writes is not idempotent on "
                            "re-runs; repeated runs may insert duplicate rows or fail on unique "
                            "key conflicts. Consider upsert where supported."
                        ),
                        fieldPath="writeStrategy",
                    )
                )
        return

    issues.append(
        PipelineValidationIssue(
            severity="error",
            code="UNSUPPORTED_WRITE_STRATEGY",
            message=f"Unsupported write strategy '{pipeline.writeStrategy}'.",
            fieldPath="writeStrategy",
        )
    )


def evaluate_pipeline_configuration(
    *,
    pipeline: PipelineResponse,
    source_connection: ConnectionRecord | None,
    destination_connection: ConnectionRecord | None,
    source_schema: DiscoveredSchemaResponse | None,
    destination_schema: DiscoveredSchemaResponse | None,
    source_object: SchemaObjectResponse | None,
    destination_object: SchemaObjectResponse | None,
    mapping: MappingResponse | None,
    capability_registry: ConnectorCapabilityRegistry | None = None,
    validated_at: datetime | None = None,
) -> PipelineValidationEvaluation:
    """Evaluate complete pipeline configuration readiness deterministically without I/O."""
    registry = capability_registry or get_connector_capability_registry()
    timestamp = validated_at if validated_at is not None else datetime.now(UTC)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)

    issues: list[PipelineValidationIssue] = []

    src_cap, dst_cap = _validate_connections_and_capabilities(
        pipeline,
        source_connection=source_connection,
        destination_connection=destination_connection,
        registry=registry,
        issues=issues,
    )

    mapped_dest_paths = _validate_objects_and_mapping(
        pipeline,
        source_schema=source_schema,
        destination_schema=destination_schema,
        source_object=source_object,
        destination_object=destination_object,
        destination_connection=destination_connection,
        dst_cap=dst_cap,
        mapping=mapping,
        issues=issues,
        validated_at=timestamp,
    )

    _validate_sync_mode(
        pipeline,
        source_object=source_object,
        destination_object=destination_object,
        destination_connection=destination_connection,
        src_cap=src_cap,
        issues=issues,
    )

    _validate_write_strategy(
        pipeline,
        destination_object=destination_object,
        destination_connection=destination_connection,
        dst_cap=dst_cap,
        mapped_dest_paths=mapped_dest_paths,
        has_mapping=mapping is not None,
        issues=issues,
    )

    error_count = sum(1 for item in issues if item.severity == "error")
    warning_count = sum(1 for item in issues if item.severity == "warning")
    summary = PipelineValidationSummary(
        isValid=(error_count == 0),
        errorCount=error_count,
        warningCount=warning_count,
        issues=issues,
        validatedAt=timestamp,
    )

    return PipelineValidationEvaluation(
        summary=summary,
        validated_mapping_version=mapping.mappingVersion if mapping is not None else None,
        validated_source_fingerprint=(
            source_schema.schemaFingerprint if source_schema is not None else None
        ),
        validated_destination_fingerprint=(
            destination_schema.schemaFingerprint if destination_schema is not None else None
        ),
    )
