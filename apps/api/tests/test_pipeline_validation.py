"""Unit tests for Task 06 connector capability registry and pipeline validation engine."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.repositories.connections import ConnectionRecord
from app.schemas.connection_test import ConnectorType
from app.schemas.mappings import (
    MappingResponse,
    MappingRuleResponse,
    MappingValidationSummary,
)
from app.schemas.pipelines import (
    PipelineResponse,
    PipelineSyncConfig,
    PipelineWriteConfig,
)
from app.schemas.schemas import (
    CanonicalFieldType,
    DiscoveredSchemaResponse,
    SchemaDefaultMetadata,
    SchemaFieldResponse,
    SchemaObjectResponse,
)
from app.services.connector_capabilities import get_connector_capability_registry
from app.services.pipeline_validation import evaluate_pipeline_configuration

_NOW = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)
_SRC_FP = "a" * 64
_DST_FP = "b" * 64


def _make_connection(
    *,
    conn_id: uuid.UUID,
    name: str,
    connector_type: ConnectorType,
    status: str = "Connected",
) -> ConnectionRecord:
    return ConnectionRecord(
        id=str(conn_id),
        name=name,
        connector_type=connector_type,
        description=None,
        endpoint="db.internal",
        config={},
        auth_configured=True,
        status=status,  # type: ignore[arg-type]
        last_tested_at=None,
        last_test_status=None,
        last_error_message=None,
        last_successful_sync=None,
        sync_frequency=None,
        created_at=_NOW.isoformat(),
        updated_at=_NOW.isoformat(),
    )


def _make_field(
    object_id: uuid.UUID,
    *,
    field_path: str,
    canonical_type: CanonicalFieldType,
    nullable: bool = False,
    is_required: bool = True,
    primary_key: bool = False,
    unique_key: bool = False,
    has_default: bool = False,
    ordinal: int = 0,
) -> SchemaFieldResponse:
    return SchemaFieldResponse(
        id=uuid.uuid4(),
        schemaObjectId=object_id,
        fieldPath=field_path,
        fieldName=field_path.split(".")[-1],
        nativeType=canonical_type,
        canonicalType=canonical_type,
        nullable=nullable,
        isRequired=is_required,
        primaryKey=primary_key,
        uniqueKey=unique_key,
        defaultMetadata=SchemaDefaultMetadata(hasDefault=True) if has_default else None,
        ordinalPosition=ordinal,
        discoverySource="catalog",
        metadata={},
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _make_object(
    schema_id: uuid.UUID,
    *,
    object_key: str,
    object_type: str = "table",
    fields_spec: list[dict[str, object]],
) -> SchemaObjectResponse:
    obj_id = uuid.uuid4()
    fields = [
        _make_field(
            obj_id,
            field_path=str(spec["path"]),
            canonical_type=spec["type"],  # type: ignore[arg-type]
            nullable=bool(spec.get("nullable", False)),
            is_required=bool(spec.get("required", True)),
            primary_key=bool(spec.get("pk", False)),
            unique_key=bool(spec.get("unique", False)),
            has_default=bool(spec.get("default", False)),
            ordinal=idx,
        )
        for idx, spec in enumerate(fields_spec)
    ]
    return SchemaObjectResponse(
        id=obj_id,
        discoveredSchemaId=schema_id,
        objectKey=object_key,
        objectName=object_key.split(".")[-1],
        objectType=object_type,  # type: ignore[arg-type]
        discoverySource="catalog",
        nativeMetadata={},
        canonicalMetadata={},
        fieldCount=len(fields),
        fields=fields,
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _make_schema(conn_id: uuid.UUID, *, fingerprint: str) -> DiscoveredSchemaResponse:
    return DiscoveredSchemaResponse(
        id=uuid.uuid4(),
        connectionId=conn_id,
        discoveryStatus="completed",
        discoveredAt=_NOW,
        schemaFingerprint=fingerprint,
        discoverySource="catalog",
        metadata={},
        objects=[],
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _make_mapping(
    *,
    mapping_id: uuid.UUID,
    src_conn_id: uuid.UUID,
    dst_conn_id: uuid.UUID,
    src_obj_key: str = "public.customers",
    dst_obj_key: str = "dw.customers",
    status: str = "valid",
    src_fp: str = _SRC_FP,
    dst_fp: str = _DST_FP,
    pairs: list[tuple[str, str]] | None = None,
) -> MappingResponse:
    mapped_pairs = pairs if pairs is not None else [("id", "id"), ("email", "email")]
    rules = [
        MappingRuleResponse(
            id=uuid.uuid4(),
            mappingId=mapping_id,
            sourceFieldPath=src_p,
            destinationFieldPath=dst_p,
            mappingType="direct",
            constantValue=None,
            transformRef=None,
            ordinalPosition=idx,
            metadata={},
            createdAt=_NOW,
            updatedAt=_NOW,
        )
        for idx, (src_p, dst_p) in enumerate(mapped_pairs)
    ]
    return MappingResponse(
        id=mapping_id,
        name="Customers Mapping",
        description=None,
        sourceConnectionId=src_conn_id,
        sourceObjectKey=src_obj_key,
        destinationConnectionId=dst_conn_id,
        destinationObjectKey=dst_obj_key,
        status=status,  # type: ignore[arg-type]
        mappingVersion=1,
        sourceSchemaFingerprint=src_fp,
        destinationSchemaFingerprint=dst_fp,
        validationSummary=MappingValidationSummary(
            isValid=(status == "valid"),
            errorCount=0 if status == "valid" else 1,
            warningCount=0,
            issues=[],
            validatedAt=_NOW,
        ),
        rules=rules,
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _make_pipeline(
    *,
    src_conn_id: uuid.UUID,
    dst_conn_id: uuid.UUID,
    mapping_id: uuid.UUID,
    src_obj_key: str = "public.customers",
    dst_obj_key: str = "dw.customers",
    sync_mode: str = "full",
    sync_config: PipelineSyncConfig | None = None,
    write_strategy: str = "upsert",
    write_config: PipelineWriteConfig | None = None,
) -> PipelineResponse:
    return PipelineResponse(
        id=uuid.uuid4(),
        name="Test Pipeline",
        description=None,
        sourceConnectionId=src_conn_id,
        sourceObjectKey=src_obj_key,
        destinationConnectionId=dst_conn_id,
        destinationObjectKey=dst_obj_key,
        mappingId=mapping_id,
        syncMode=sync_mode,  # type: ignore[arg-type]
        syncConfig=sync_config or PipelineSyncConfig(),
        writeStrategy=write_strategy,  # type: ignore[arg-type]
        writeConfig=write_config or PipelineWriteConfig(conflictKeyFields=["id"]),
        status="draft",
        isEnabled=True,
        pipelineVersion=1,
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def test_connector_capability_registry_grounding() -> None:
    reg = get_connector_capability_registry()
    all_caps = {item.connectorType: item for item in reg.list_all().items}
    assert set(all_caps) == {"PostgreSQL", "MySQL", "MongoDB", "REST API", "CSV", "JSON"}

    for cap in all_caps.values():
        assert cap.canDiscoverSchemas is True
        assert cap.supportsReplaceDataset is False
        if cap.connectorType in ("PostgreSQL", "MongoDB"):
            assert cap.executionImplemented is True
        else:
            assert cap.executionImplemented is False

    assert all_caps["PostgreSQL"].canExtractData is True
    assert all_caps["PostgreSQL"].canWriteData is True
    assert all_caps["PostgreSQL"].supportsTransactionalWrites is True
    assert all_caps["MongoDB"].canWriteData is True
    assert all_caps["MongoDB"].supportsTransactionalWrites is False
    assert all_caps["REST API"].canExtractData is True
    assert all_caps["REST API"].canWriteData is False
    assert all_caps["CSV"].canExtractData is False
    assert all_caps["CSV"].canWriteData is False
    assert all_caps["JSON"].canExtractData is False
    assert all_caps["JSON"].canWriteData is False


def test_validation_passes_for_full_and_incremental_upsert_pipelines() -> None:
    src_id, dst_id, map_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src_schema = _make_schema(src_id, fingerprint=_SRC_FP)
    dst_schema = _make_schema(dst_id, fingerprint=_DST_FP)
    src_obj = _make_object(
        src_schema.id,
        object_key="public.customers",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True},
            {"path": "email", "type": "string"},
            {"path": "updated_at", "type": "datetime", "nullable": False},
        ],
    )
    dst_obj = _make_object(
        dst_schema.id,
        object_key="dw.customers",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True},
            {"path": "email", "type": "string"},
        ],
    )
    mapping = _make_mapping(mapping_id=map_id, src_conn_id=src_id, dst_conn_id=dst_id)

    full_eval = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(src_conn_id=src_id, dst_conn_id=dst_id, mapping_id=map_id),
        source_connection=_make_connection(
            conn_id=src_id, name="SrcPG", connector_type="PostgreSQL"
        ),
        destination_connection=_make_connection(
            conn_id=dst_id, name="DstMySQL", connector_type="MySQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
        validated_at=_NOW,
    )
    assert full_eval.summary.isValid is True
    assert full_eval.summary.errorCount == 0
    assert full_eval.validated_mapping_version == 1
    assert full_eval.validated_source_fingerprint == _SRC_FP

    incr_eval = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
                lookbackWindowSeconds=120,
                initialCursorValue="2026-11-01T00:00:00Z",
            ),
        ),
        source_connection=_make_connection(
            conn_id=src_id, name="SrcPG", connector_type="PostgreSQL"
        ),
        destination_connection=_make_connection(
            conn_id=dst_id, name="DstPG", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
        validated_at=_NOW,
    )
    assert incr_eval.summary.isValid is True
    assert incr_eval.summary.errorCount == 0


def test_validation_rejects_incompatible_cursor_types_and_lookback_with_insert_only() -> None:
    src_id, dst_id, map_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src_schema = _make_schema(src_id, fingerprint=_SRC_FP)
    dst_schema = _make_schema(dst_id, fingerprint=_DST_FP)
    src_obj = _make_object(
        src_schema.id,
        object_key="public.customers",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True},
            {"path": "email", "type": "string"},
            {"path": "updated_at", "type": "datetime", "nullable": True},
        ],
    )
    dst_obj = _make_object(
        dst_schema.id,
        object_key="dw.customers",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True},
            {"path": "email", "type": "string"},
        ],
    )
    mapping = _make_mapping(mapping_id=map_id, src_conn_id=src_id, dst_conn_id=dst_id)

    bad_cursor = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="email",
                cursorStrategy="timestamp",
                lookbackWindowSeconds=60,
                initialCursorValue="not-a-timestamp",
            ),
            write_strategy="insert_only",
            write_config=PipelineWriteConfig(conflictKeyFields=[], conflictBehavior="fail"),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    codes = {issue.code for issue in bad_cursor.summary.issues}
    assert bad_cursor.summary.isValid is False
    assert "CURSOR_TYPE_INCOMPATIBLE" in codes
    assert "LOOKBACK_REQUIRES_IDEMPOTENT_WRITE" in codes
    assert "INVALID_INITIAL_CURSOR" in codes

    # Nullable cursor warning passes without error
    nullable_warn = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
            ),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    assert nullable_warn.summary.isValid is True
    assert any(i.code == "NULLABLE_CURSOR_FIELD" for i in nullable_warn.summary.issues)


def test_validation_enforces_upsert_uniqueness_and_mongo_id_support() -> None:
    src_id, dst_id, map_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src_schema = _make_schema(src_id, fingerprint=_SRC_FP)
    dst_schema = _make_schema(dst_id, fingerprint=_DST_FP)
    src_obj = _make_object(
        src_schema.id,
        object_key="public.customers",
        fields_spec=[
            {"path": "id", "type": "string", "pk": True},
            {"path": "email", "type": "string"},
        ],
    )
    dst_obj_no_unique = _make_object(
        dst_schema.id,
        object_key="dw.customers",
        fields_spec=[
            {"path": "id", "type": "string", "pk": False},
            {"path": "email", "type": "string", "unique": False},
        ],
    )
    mapping = _make_mapping(mapping_id=map_id, src_conn_id=src_id, dst_conn_id=dst_id)

    non_unique = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            mapping_id=map_id,
            write_strategy="upsert",
            write_config=PipelineWriteConfig(conflictKeyFields=["email"]),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj_no_unique,
        mapping=mapping,
    )
    assert non_unique.summary.isValid is False
    assert any(i.code == "CONFLICT_KEY_NOT_UNIQUE" for i in non_unique.summary.issues)

    # MongoDB destination allows `_id` implicitly even if `primaryKey` flag was omitted
    mongo_dst_obj = _make_object(
        dst_schema.id,
        object_key="customers",
        object_type="collection",
        fields_spec=[
            {"path": "_id", "type": "string", "pk": False},
            {"path": "email", "type": "string"},
        ],
    )
    mongo_map = _make_mapping(
        mapping_id=map_id,
        src_conn_id=src_id,
        dst_conn_id=dst_id,
        dst_obj_key="customers",
        pairs=[("id", "_id"), ("email", "email")],
    )
    mongo_ok = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            dst_obj_key="customers",
            mapping_id=map_id,
            write_strategy="upsert",
            write_config=PipelineWriteConfig(conflictKeyFields=["_id"]),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Mongo", connector_type="MongoDB"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=mongo_dst_obj,
        mapping=mongo_map,
    )
    assert mongo_ok.summary.isValid is True


def test_validation_rejects_readonly_views_csv_rest_destinations_and_schema_drift() -> None:
    src_id, dst_id, map_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src_schema = _make_schema(src_id, fingerprint=_SRC_FP)
    dst_schema = _make_schema(dst_id, fingerprint=_DST_FP)
    src_obj = _make_object(
        src_schema.id,
        object_key="public.customers",
        fields_spec=[{"path": "id", "type": "integer", "pk": True}],
    )
    view_dst_obj = _make_object(
        dst_schema.id,
        object_key="dw.customers_view",
        object_type="view",
        fields_spec=[{"path": "id", "type": "integer", "pk": True}],
    )
    stale_mapping = _make_mapping(
        mapping_id=map_id,
        src_conn_id=src_id,
        dst_conn_id=dst_id,
        dst_obj_key="dw.customers_view",
        status="draft",
        src_fp="c" * 64,
        pairs=[("id", "id")],
    )

    eval_view = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            dst_obj_key="dw.customers_view",
            mapping_id=map_id,
        ),
        source_connection=_make_connection(conn_id=src_id, name="CSV", connector_type="CSV"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="DstPG", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=view_dst_obj,
        mapping=stale_mapping,
    )
    codes = {issue.code for issue in eval_view.summary.issues}
    assert eval_view.summary.isValid is False
    assert "CONNECTOR_READ_UNSUPPORTED" in codes
    assert "DESTINATION_OBJECT_READ_ONLY" in codes
    assert "MAPPING_NOT_VALID" in codes
    assert "SOURCE_SCHEMA_DRIFT_DETECTED" in codes

    # REST API cannot be destination in v1
    rest_dst = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            dst_obj_key="POST /v1/items",
            mapping_id=map_id,
            write_strategy="insert_only",
            write_config=PipelineWriteConfig(conflictKeyFields=[]),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="RestDst", connector_type="REST API"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=view_dst_obj,
        mapping=stale_mapping,
    )
    rest_codes = {issue.code for issue in rest_dst.summary.issues}
    assert "CONNECTOR_WRITE_UNSUPPORTED" in rest_codes
    assert "INSERT_ONLY_UNSUPPORTED" in rest_codes


def test_task08_nullable_monotonic_timestamp_tie_and_connector_incremental_rules() -> None:
    src_id, dst_id, map_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src_schema = _make_schema(src_id, fingerprint=_SRC_FP)
    dst_schema = _make_schema(dst_id, fingerprint=_DST_FP)
    src_obj = _make_object(
        src_schema.id,
        object_key="public.events",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True, "nullable": False},
            {"path": "nullable_seq", "type": "integer", "nullable": True},
            {"path": "updated_at", "type": "datetime", "nullable": False},
            {"path": "email", "type": "string"},
        ],
    )
    dst_obj = _make_object(
        dst_schema.id,
        object_key="dw.events",
        fields_spec=[
            {"path": "id", "type": "integer", "pk": True, "nullable": False},
            {"path": "email", "type": "string", "unique": True, "nullable": False},
        ],
    )
    mapping = _make_mapping(
        mapping_id=map_id,
        src_conn_id=src_id,
        dst_conn_id=dst_id,
        src_obj_key="public.events",
        dst_obj_key="dw.events",
    )

    # 1. Nullable monotonic_id rejected loudly
    nullable_mono = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            src_obj_key="public.events",
            dst_obj_key="dw.events",
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="nullable_seq",
                cursorStrategy="monotonic_id",
            ),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    assert nullable_mono.summary.isValid is False
    assert "NULLABLE_MONOTONIC_CURSOR_UNSUPPORTED" in {i.code for i in nullable_mono.summary.issues}

    # 2. Timestamp + insert_only fail rejected because >= tie overlap requires idempotency
    ts_non_idempotent = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            src_obj_key="public.events",
            dst_obj_key="dw.events",
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
                lookbackWindowSeconds=0,
            ),
            write_strategy="insert_only",
            write_config=PipelineWriteConfig(conflictKeyFields=[], conflictBehavior="fail"),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    assert ts_non_idempotent.summary.isValid is False
    assert "TIMESTAMP_TIE_REQUIRES_IDEMPOTENT_WRITE" in {
        i.code for i in ts_non_idempotent.summary.issues
    }

    # 3. Timestamp + insert_only(skip) on unique key IS valid for idempotent tie handling
    ts_skip_ok = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            src_obj_key="public.events",
            dst_obj_key="dw.events",
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
                lookbackWindowSeconds=0,
            ),
            write_strategy="insert_only",
            write_config=PipelineWriteConfig(conflictKeyFields=[], conflictBehavior="skip"),
        ),
        source_connection=_make_connection(conn_id=src_id, name="Src", connector_type="PostgreSQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    assert ts_skip_ok.summary.isValid is True

    # 4. MySQL source incremental passes config validation (capability supports incremental)
    # while runtime execution service enforces incrementalExecutionImplemented=False.
    mysql_inc = evaluate_pipeline_configuration(
        pipeline=_make_pipeline(
            src_conn_id=src_id,
            dst_conn_id=dst_id,
            src_obj_key="public.events",
            dst_obj_key="dw.events",
            mapping_id=map_id,
            sync_mode="incremental",
            sync_config=PipelineSyncConfig(
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
            ),
        ),
        source_connection=_make_connection(conn_id=src_id, name="MySQL", connector_type="MySQL"),
        destination_connection=_make_connection(
            conn_id=dst_id, name="Dst", connector_type="PostgreSQL"
        ),
        source_schema=src_schema,
        destination_schema=dst_schema,
        source_object=src_obj,
        destination_object=dst_obj,
        mapping=mapping,
    )
    assert mysql_inc.summary.isValid is True
