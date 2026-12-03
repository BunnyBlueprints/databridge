"""FastAPI API & live PostgreSQL 16 integration tests for Task 06 pipelines."""

from __future__ import annotations

import base64
import copy
import inspect
import json
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from app.core.config import Settings
from app.db.errors import DatabaseConflictError
from app.db.migrations import MigrationRunner
from app.db.pool import DatabaseManager
from app.main import create_app
from app.repositories.connections import ConnectionRecord
from app.schemas.mappings import MappingResponse, MappingRuleResponse, MappingValidationSummary
from app.schemas.pipelines import (
    PipelineCreate,
    PipelineResponse,
    PipelineStatus,
    PipelineUpdate,
    PipelineValidationSummary,
    validate_pipeline_configuration_combination,
)
from app.schemas.schemas import (
    DiscoveredSchemaResponse,
    SchemaFieldResponse,
    SchemaObjectResponse,
)
from app.services.pipelines import PipelineService

_KEY_V1_B64 = base64.b64encode(bytes(range(1, 33))).decode("ascii")


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql://databridge:test_db_pw@127.0.0.1:5432/databridge",  # type: ignore[arg-type]
        credential_encryption_keys=json.dumps({"k1": _KEY_V1_B64}),  # type: ignore[arg-type]
        credential_active_key_id="k1",
    )


class _StubConnectionRepo:
    def __init__(self, records: dict[str, ConnectionRecord]) -> None:
        self._records = records

    async def get_by_id(self, connection_id: str, **_kw: Any) -> ConnectionRecord | None:
        return self._records.get(connection_id)


class _StubSchemaRepo:
    def __init__(
        self,
        schemas: dict[str, DiscoveredSchemaResponse],
        objects: dict[tuple[str, str], SchemaObjectResponse],
    ) -> None:
        self._schemas = schemas
        self._objects = objects

    async def get_latest_by_connection_id(
        self, connection_id: str, **_kw: Any
    ) -> DiscoveredSchemaResponse | None:
        return self._schemas.get(connection_id)

    async def get_object_by_key(
        self, connection_id: str, object_key: str, **_kw: Any
    ) -> SchemaObjectResponse | None:
        return self._objects.get((connection_id, object_key))


class _StubMappingRepo:
    def __init__(self, mappings: dict[str, MappingResponse]) -> None:
        self._mappings = mappings

    async def get_by_id(self, mapping_id: str, **_kw: Any) -> MappingResponse | None:
        return self._mappings.get(mapping_id)


class _InMemoryPipelineRepo:
    def __init__(self) -> None:
        self._rows: dict[str, PipelineResponse] = {}
        self.simulate_concurrent_bump_once = False

    async def create(self, payload: PipelineCreate, **_kw: Any) -> PipelineResponse:
        lower_name = payload.name.strip().lower()
        for item in self._rows.values():
            if item.name.strip().lower() == lower_name:
                raise DatabaseConflictError(
                    "A pipeline with this name already exists.",
                    error_code="DUPLICATE_PIPELINE",
                )
        now = datetime.now(UTC)
        rec = PipelineResponse(
            id=uuid.uuid4(),
            name=payload.name,
            description=payload.description,
            sourceConnectionId=payload.sourceConnectionId,
            sourceObjectKey=payload.sourceObjectKey,
            destinationConnectionId=payload.destinationConnectionId,
            destinationObjectKey=payload.destinationObjectKey,
            mappingId=payload.mappingId,
            syncMode=payload.syncMode,
            syncConfig=copy.deepcopy(payload.syncConfig),
            writeStrategy=payload.writeStrategy,
            writeConfig=copy.deepcopy(payload.writeConfig),
            status="draft",
            isEnabled=True,
            pipelineVersion=1,
            createdAt=now,
            updatedAt=now,
        )
        self._rows[str(rec.id)] = rec
        return rec

    async def get_by_id(self, pipeline_id: str, **_kw: Any) -> PipelineResponse | None:
        return self._rows.get(pipeline_id)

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
        **_kw: Any,
    ) -> tuple[list[PipelineResponse], int]:
        eff_incl_arch = include_archived or status_filter == "archived"
        items = list(self._rows.values())
        items.sort(key=lambda r: (r.createdAt, str(r.id)), reverse=True)
        filtered: list[PipelineResponse] = []
        for item in items:
            if source_connection_id and str(item.sourceConnectionId) != source_connection_id:
                continue
            if (
                destination_connection_id
                and str(item.destinationConnectionId) != destination_connection_id
            ):
                continue
            if mapping_id and str(item.mappingId) != mapping_id:
                continue
            if status_filter and item.status != status_filter:
                continue
            if is_enabled is not None and item.isEnabled != is_enabled:
                continue
            if not eff_incl_arch and item.status == "archived":
                continue
            if search_query and search_query.strip():
                q = search_query.strip().lower()
                haystack = " ".join(
                    [
                        item.name.lower(),
                        (item.description or "").lower(),
                        item.sourceObjectKey.lower(),
                        item.destinationObjectKey.lower(),
                    ]
                )
                if q not in haystack:
                    continue
            filtered.append(item)
        return filtered[offset : offset + limit], len(filtered)

    async def update(
        self, pipeline_id: str, payload: PipelineUpdate, **_kw: Any
    ) -> PipelineResponse | None:
        existing = self._rows.get(pipeline_id)
        if existing is None:
            return None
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
                "Pipeline was modified concurrently.",
                error_code="PIPELINE_VERSION_CONFLICT",
            )
        fields_set = payload.model_fields_set
        next_name = payload.name if payload.name is not None else existing.name
        for pid, item in self._rows.items():
            if pid != pipeline_id and item.name.strip().lower() == next_name.strip().lower():
                raise DatabaseConflictError(
                    "A pipeline with this name already exists.",
                    error_code="DUPLICATE_PIPELINE",
                )

        next_sync_mode = payload.syncMode if payload.syncMode is not None else existing.syncMode
        next_sync_cfg = (
            payload.syncConfig if payload.syncConfig is not None else existing.syncConfig
        )
        next_write_strat = (
            payload.writeStrategy if payload.writeStrategy is not None else existing.writeStrategy
        )
        next_write_cfg = (
            payload.writeConfig if payload.writeConfig is not None else existing.writeConfig
        )
        next_src_conn = payload.sourceConnectionId or existing.sourceConnectionId
        next_src_obj = payload.sourceObjectKey or existing.sourceObjectKey
        next_dst_conn = payload.destinationConnectionId or existing.destinationConnectionId
        next_dst_obj = payload.destinationObjectKey or existing.destinationObjectKey
        validate_pipeline_configuration_combination(
            source_connection_id=next_src_conn,
            source_object_key=next_src_obj,
            destination_connection_id=next_dst_conn,
            destination_object_key=next_dst_obj,
            sync_mode=next_sync_mode,
            sync_config=next_sync_cfg,
            write_strategy=next_write_strat,
            write_config=next_write_cfg,
        )
        updated = existing.model_copy(
            update={
                "name": next_name,
                "description": (
                    payload.description if "description" in fields_set else existing.description
                ),
                "sourceConnectionId": next_src_conn,
                "sourceObjectKey": next_src_obj,
                "destinationConnectionId": next_dst_conn,
                "destinationObjectKey": next_dst_obj,
                "mappingId": payload.mappingId or existing.mappingId,
                "syncMode": next_sync_mode,
                "syncConfig": next_sync_cfg,
                "writeStrategy": next_write_strat,
                "writeConfig": next_write_cfg,
                "status": "draft" if existing.isEnabled else "disabled",
                "pipelineVersion": existing.pipelineVersion + 1,
                "lastValidatedMappingVersion": None,
                "lastValidatedSourceFingerprint": None,
                "lastValidatedDestinationFingerprint": None,
                "validationSummary": None,
                "updatedAt": datetime.now(UTC),
            }
        )
        self._rows[pipeline_id] = updated
        return updated

    async def set_enabled(
        self,
        pipeline_id: str,
        *,
        enabled: bool,
        expected_version: int | None = None,
        **_kw: Any,
    ) -> PipelineResponse | None:
        existing = self._rows.get(pipeline_id)
        if existing is None:
            return None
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
        next_status: PipelineStatus = (
            ("draft" if existing.status == "disabled" else existing.status)
            if enabled
            else "disabled"
        )
        updated = existing.model_copy(
            update={
                "isEnabled": enabled,
                "status": next_status,
                "pipelineVersion": existing.pipelineVersion + 1,
                "updatedAt": datetime.now(UTC),
            }
        )
        self._rows[pipeline_id] = updated
        return updated

    async def archive(
        self, pipeline_id: str, *, expected_version: int | None = None, **_kw: Any
    ) -> PipelineResponse | None:
        existing = self._rows.get(pipeline_id)
        if existing is None:
            return None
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
        now = datetime.now(UTC)
        updated = existing.model_copy(
            update={
                "status": "archived",
                "isEnabled": False,
                "archivedAt": now,
                "pipelineVersion": existing.pipelineVersion + 1,
                "updatedAt": now,
            }
        )
        self._rows[pipeline_id] = updated
        return updated

    async def update_validation_outcome(
        self,
        pipeline_id: str,
        *,
        status: str,
        validation_summary: PipelineValidationSummary,
        expected_pipeline_version: int | None = None,
        validated_mapping_version: int | None = None,
        validated_source_fingerprint: str | None = None,
        validated_destination_fingerprint: str | None = None,
        **_kw: Any,
    ) -> PipelineResponse | None:
        existing = self._rows.get(pipeline_id)
        if existing is None:
            return None
        if self.simulate_concurrent_bump_once:
            self.simulate_concurrent_bump_once = False
            raise DatabaseConflictError(
                "Pipeline was modified concurrently during validation.",
                error_code="PIPELINE_VERSION_CONFLICT",
            )
        if (
            expected_pipeline_version is not None
            and existing.pipelineVersion != expected_pipeline_version
        ):
            raise DatabaseConflictError(
                "Pipeline was modified concurrently during validation.",
                error_code="PIPELINE_VERSION_CONFLICT",
            )
        updated = existing.model_copy(
            update={
                "status": status,
                "lastValidatedMappingVersion": validated_mapping_version,
                "lastValidatedSourceFingerprint": validated_source_fingerprint,
                "lastValidatedDestinationFingerprint": validated_destination_fingerprint,
                "validationSummary": validation_summary,
                "updatedAt": datetime.now(UTC),
            }
        )
        self._rows[pipeline_id] = updated
        return updated


def _build_offline_app_fixture() -> tuple[Any, dict[str, Any]]:
    now = datetime.now(UTC)
    src_conn_id = uuid.uuid4()
    dst_conn_id = uuid.uuid4()
    map_id = uuid.uuid4()
    src_fp = "a" * 64
    dst_fp = "b" * 64

    connections = {
        str(src_conn_id): ConnectionRecord(
            id=str(src_conn_id),
            name="PG Source",
            connector_type="PostgreSQL",
            description=None,
            endpoint="db.src:5432/app",
            config={"host": "db.src", "port": 5432, "database": "app"},
            auth_configured=True,
            status="Connected",
            last_tested_at=None,
            last_test_status=None,
            last_error_message=None,
            last_successful_sync=None,
            sync_frequency=None,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        ),
        str(dst_conn_id): ConnectionRecord(
            id=str(dst_conn_id),
            name="MySQL DW",
            connector_type="MySQL",
            description=None,
            endpoint="db.dst:3306/dw",
            config={"host": "db.dst", "port": 3306, "database": "dw"},
            auth_configured=True,
            status="Connected",
            last_tested_at=None,
            last_test_status=None,
            last_error_message=None,
            last_successful_sync=None,
            sync_frequency=None,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        ),
    }

    src_schema = DiscoveredSchemaResponse(
        id=uuid.uuid4(),
        connectionId=src_conn_id,
        discoveryStatus="completed",
        discoveredAt=now,
        schemaFingerprint=src_fp,
        discoverySource="catalog",
        metadata={},
        objects=[],
        createdAt=now,
        updatedAt=now,
    )
    dst_schema = DiscoveredSchemaResponse(
        id=uuid.uuid4(),
        connectionId=dst_conn_id,
        discoveryStatus="completed",
        discoveredAt=now,
        schemaFingerprint=dst_fp,
        discoverySource="catalog",
        metadata={},
        objects=[],
        createdAt=now,
        updatedAt=now,
    )
    src_obj_id, dst_obj_id = uuid.uuid4(), uuid.uuid4()
    src_obj = SchemaObjectResponse(
        id=src_obj_id,
        discoveredSchemaId=src_schema.id,
        objectKey="public.customers",
        objectName="customers",
        objectType="table",
        discoverySource="catalog",
        nativeMetadata={},
        canonicalMetadata={},
        fieldCount=2,
        fields=[
            SchemaFieldResponse(
                id=uuid.uuid4(),
                schemaObjectId=src_obj_id,
                fieldPath="id",
                fieldName="id",
                nativeType="integer",
                canonicalType="integer",
                nullable=False,
                isRequired=True,
                primaryKey=True,
                uniqueKey=False,
                ordinalPosition=0,
                discoverySource="catalog",
                metadata={},
                createdAt=now,
                updatedAt=now,
            ),
            SchemaFieldResponse(
                id=uuid.uuid4(),
                schemaObjectId=src_obj_id,
                fieldPath="updated_at",
                fieldName="updated_at",
                nativeType="timestamptz",
                canonicalType="datetime",
                nullable=False,
                isRequired=True,
                primaryKey=False,
                uniqueKey=False,
                ordinalPosition=1,
                discoverySource="catalog",
                metadata={},
                createdAt=now,
                updatedAt=now,
            ),
        ],
        createdAt=now,
        updatedAt=now,
    )
    dst_obj = SchemaObjectResponse(
        id=dst_obj_id,
        discoveredSchemaId=dst_schema.id,
        objectKey="dw.customers",
        objectName="customers",
        objectType="table",
        discoverySource="catalog",
        nativeMetadata={},
        canonicalMetadata={},
        fieldCount=1,
        fields=[
            SchemaFieldResponse(
                id=uuid.uuid4(),
                schemaObjectId=dst_obj_id,
                fieldPath="id",
                fieldName="id",
                nativeType="bigint",
                canonicalType="integer",
                nullable=False,
                isRequired=True,
                primaryKey=True,
                uniqueKey=False,
                ordinalPosition=0,
                discoverySource="catalog",
                metadata={},
                createdAt=now,
                updatedAt=now,
            ),
        ],
        createdAt=now,
        updatedAt=now,
    )
    mappings = {
        str(map_id): MappingResponse(
            id=map_id,
            name="Valid Customers Map",
            sourceConnectionId=src_conn_id,
            sourceObjectKey="public.customers",
            destinationConnectionId=dst_conn_id,
            destinationObjectKey="dw.customers",
            status="valid",
            mappingVersion=1,
            sourceSchemaFingerprint=src_fp,
            destinationSchemaFingerprint=dst_fp,
            validationSummary=MappingValidationSummary(
                isValid=True,
                errorCount=0,
                warningCount=0,
                issues=[],
                validatedAt=now,
            ),
            rules=[
                MappingRuleResponse(
                    id=uuid.uuid4(),
                    mappingId=map_id,
                    sourceFieldPath="id",
                    destinationFieldPath="id",
                    mappingType="direct",
                    ordinalPosition=0,
                    metadata={},
                    createdAt=now,
                    updatedAt=now,
                )
            ],
            createdAt=now,
            updatedAt=now,
        )
    }

    schemas = {str(src_conn_id): src_schema, str(dst_conn_id): dst_schema}
    objects = {
        (str(src_conn_id), "public.customers"): src_obj,
        (str(dst_conn_id), "dw.customers"): dst_obj,
    }

    class _NoopDbManager:
        is_configured = True

        async def startup(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    from tests.auth_helpers import override_actor

    pipe_repo = _InMemoryPipelineRepo()
    app = override_actor(create_app(_make_settings(), database_manager=_NoopDbManager()))  # type: ignore[arg-type]
    app.state.pipeline_service = PipelineService(
        connection_repo=_StubConnectionRepo(connections),  # type: ignore[arg-type]
        schema_repo=_StubSchemaRepo(schemas, objects),  # type: ignore[arg-type]
        mapping_repo=_StubMappingRepo(mappings),  # type: ignore[arg-type]
        pipeline_repo=pipe_repo,  # type: ignore[arg-type]
    )
    return app, {
        "src_conn_id": str(src_conn_id),
        "dst_conn_id": str(dst_conn_id),
        "map_id": str(map_id),
        "mappings": mappings,
        "schemas": schemas,
        "pipe_repo": pipe_repo,
    }


def test_pipeline_service_never_imports_credentials_or_encryption() -> None:
    src = inspect.getsource(PipelineService)
    assert "connection_credentials" not in src
    assert "CredentialEncryption" not in src
    assert "decrypt" not in src


def test_pipelines_api_capabilities_crud_validation_conflicts_and_archive() -> None:
    app, ctx = _build_offline_app_fixture()
    with TestClient(app) as client:
        # 1. Capabilities endpoint exposes truthful execution capabilities
        cap_resp = client.get("/api/v1/pipelines/capabilities")
        assert cap_resp.status_code == 200
        caps = {c["connectorType"]: c for c in cap_resp.json()["items"]}
        assert caps["PostgreSQL"]["supportsUpsert"] is True
        assert caps["PostgreSQL"]["executionImplemented"] is True
        assert caps["MongoDB"]["executionImplemented"] is True
        assert caps["MySQL"]["executionImplemented"] is False
        assert caps["REST API"]["canWriteData"] is False
        assert caps["CSV"]["canExtractData"] is False

        # 2. Invalid secret/forbidden payload rejected with 422 INVALID_PIPELINE_CONFIG
        bad_create = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Bad Pipeline",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["password"]},
            },
        )
        assert bad_create.status_code == 422
        assert bad_create.json()["errorCode"] == "INVALID_PIPELINE_CONFIG"
        assert (
            "password" not in bad_create.text.lower() or "forbidden key" in bad_create.text.lower()
        )

        # 3. Create pipeline -> draft, enriched connection/mapping summaries, no secrets
        create_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "Customers Sync Pipeline",
                "description": "Initial pipeline",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "syncConfig": {"batchSize": 500},
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["id"]},
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        created = create_resp.json()
        pid = created["id"]
        assert created["status"] == "draft"
        assert created["isEnabled"] is True
        assert created["pipelineVersion"] == 1
        assert created["sourceConnection"]["name"] == "PG Source"
        assert created["destinationConnection"]["name"] == "MySQL DW"
        assert created["mapping"]["name"] == "Valid Customers Map"
        assert "config" not in created["sourceConnection"]

        # Duplicate name -> 409 DUPLICATE_PIPELINE
        dup_resp = client.post(
            "/api/v1/pipelines",
            json={
                "name": "  customers sync pipeline  ",
                "sourceConnectionId": ctx["src_conn_id"],
                "sourceObjectKey": "public.customers",
                "destinationConnectionId": ctx["dst_conn_id"],
                "destinationObjectKey": "dw.customers",
                "mappingId": ctx["map_id"],
                "syncMode": "full",
                "writeStrategy": "insert_only",
            },
        )
        assert dup_resp.status_code == 409
        assert dup_resp.json()["errorCode"] == "DUPLICATE_PIPELINE"

        # 4. Validate -> becomes ready
        val_resp = client.post(f"/api/v1/pipelines/{pid}/validate", json={"expectedVersion": 1})
        assert val_resp.status_code == 200, val_resp.text
        assert val_resp.json()["status"] == "ready"
        assert val_resp.json()["validationSummary"]["isValid"] is True

        # Concurrent validation race -> 409 PIPELINE_VERSION_CONFLICT
        ctx["pipe_repo"].simulate_concurrent_bump_once = True
        race_resp = client.post(f"/api/v1/pipelines/{pid}/validate")
        assert race_resp.status_code == 409
        assert race_resp.json()["errorCode"] == "PIPELINE_VERSION_CONFLICT"

        # 5. Partial PUT update -> preserves omitted fields, resets to draft, increments v2
        upd_resp = client.put(
            f"/api/v1/pipelines/{pid}",
            json={
                "description": "Incremental cursor enabled",
                "syncMode": "incremental",
                "syncConfig": {
                    "cursorFieldPath": "updated_at",
                    "cursorStrategy": "timestamp",
                    "lookbackWindowSeconds": 60,
                },
                "expectedVersion": 1,
            },
        )
        assert upd_resp.status_code == 200, upd_resp.text
        upd_json = upd_resp.json()
        assert upd_json["pipelineVersion"] == 2
        assert upd_json["status"] == "draft"
        assert upd_json["name"] == "Customers Sync Pipeline"
        assert upd_json["writeConfig"]["conflictKeyFields"] == ["id"]

        # Stale version conflict -> 409 PIPELINE_VERSION_CONFLICT
        stale_resp = client.put(
            f"/api/v1/pipelines/{pid}",
            json={"name": "Should Conflict", "expectedVersion": 1},
        )
        assert stale_resp.status_code == 409
        assert stale_resp.json()["errorCode"] == "PIPELINE_VERSION_CONFLICT"

        # 6. Disable & re-enable (valid -> becomes draft)
        dis_resp = client.post(f"/api/v1/pipelines/{pid}/disable", json={"expectedVersion": 2})
        assert dis_resp.status_code == 200
        assert dis_resp.json()["status"] == "disabled"
        assert dis_resp.json()["isEnabled"] is False

        en_resp = client.post(f"/api/v1/pipelines/{pid}/enable", json={"expectedVersion": 3})
        assert en_resp.status_code == 200
        assert en_resp.json()["status"] == "draft"
        assert en_resp.json()["isEnabled"] is True

        # 7. Make validation fail (schema drift) -> marks invalid & blocks enable
        ctx["schemas"][ctx["src_conn_id"]] = ctx["schemas"][ctx["src_conn_id"]].model_copy(
            update={"schemaFingerprint": "f" * 64}
        )
        fail_val = client.post(f"/api/v1/pipelines/{pid}/validate")
        assert fail_val.status_code == 200
        assert fail_val.json()["status"] == "invalid"
        assert any(
            issue["code"] == "SOURCE_SCHEMA_DRIFT_DETECTED"
            for issue in fail_val.json()["validationSummary"]["issues"]
        )

        # Invalid pipeline cannot be enabled -> 422
        cannot_enable = client.post(f"/api/v1/pipelines/{pid}/enable")
        assert cannot_enable.status_code == 422
        assert cannot_enable.json()["errorCode"] == "INVALID_PIPELINE_CONFIG"

        # 8. List filtering & default archive exclusion
        list_resp = client.get(
            "/api/v1/pipelines",
            params={"status": "invalid", "q": "Customers", "limit": 10, "offset": 0},
        )
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1

        # 9. Non-destructive DELETE/Archive & immutability
        arch_resp = client.delete(f"/api/v1/pipelines/{pid}")
        assert arch_resp.status_code == 200
        assert arch_resp.json()["status"] == "archived"
        assert arch_resp.json()["isEnabled"] is False

        default_list = client.get("/api/v1/pipelines")
        assert default_list.status_code == 200
        assert default_list.json()["total"] == 0

        incl_list = client.get("/api/v1/pipelines", params={"includeArchived": "true"})
        assert incl_list.status_code == 200
        assert incl_list.json()["total"] == 1

        # Immutable after archive
        assert client.put(f"/api/v1/pipelines/{pid}", json={"name": "Nope"}).status_code == 409
        assert client.post(f"/api/v1/pipelines/{pid}/validate").status_code == 409
        assert client.post(f"/api/v1/pipelines/{pid}/enable").status_code == 409


@pytest.mark.anyio
@pytest.mark.skipif(
    not os.environ.get("DATABRIDGE_TEST_DATABASE_URL"),
    reason="DATABRIDGE_TEST_DATABASE_URL is not set; skipping live PostgreSQL 16 API test.",
)
async def test_pipelines_api_full_lifecycle_live_postgres() -> None:
    db_url = os.environ["DATABRIDGE_TEST_DATABASE_URL"]
    settings = Settings(
        database_url=db_url,  # type: ignore[arg-type]
        credential_encryption_keys=json.dumps({"k1": _KEY_V1_B64}),  # type: ignore[arg-type]
        credential_active_key_id="k1",
    )
    iso_schema = f"t06_api_{uuid.uuid4().hex[:10]}"
    assert re.fullmatch(r"[a-z0-9_]+", iso_schema) is not None

    manager = DatabaseManager(settings)
    await manager.startup()
    src_conn_id: str | None = None
    dst_conn_id: str | None = None
    mapping_id: str | None = None
    pipeline_id: str | None = None

    try:
        runner = MigrationRunner(manager)
        await runner.apply_pending()
        await manager.shutdown()

        app = create_app(settings, database_manager=DatabaseManager(settings))
        suffix = uuid.uuid4().hex[:8]
        with TestClient(app) as client:
            from tests.auth_helpers import login_live_test_client

            login_live_test_client(client, app)
            # 1. Create source PostgreSQL & destination MySQL connections
            src_res = client.post(
                "/api/v1/connections",
                json={
                    "name": f"t06-src-pg-{suffix}",
                    "connectorType": "PostgreSQL",
                    "config": {
                        "host": "db.src.internal",
                        "port": 5432,
                        "database": "app",
                    },
                    "credentials": {
                        "username": "src_user",
                        "password": "super_secret_src_pw",
                    },
                },
            )
            assert src_res.status_code == 201, src_res.text
            src_conn_id = src_res.json()["id"]

            dst_res = client.post(
                "/api/v1/connections",
                json={
                    "name": f"t06-dst-mysql-{suffix}",
                    "connectorType": "MySQL",
                    "config": {
                        "host": "db.dst.internal",
                        "port": 3306,
                        "database": "warehouse",
                    },
                    "credentials": {
                        "username": "dst_user",
                        "password": "super_secret_dst_pw",
                    },
                },
            )
            assert dst_res.status_code == 201, dst_res.text
            dst_conn_id = dst_res.json()["id"]

            # Seed discovered schemas cleanly using active SchemaRepository
            schema_repo = app.state.schema_repository
            from app.schemas.schemas import (
                DiscoveredSchemaCreate,
                SchemaFieldInput,
                SchemaObjectInput,
            )

            await schema_repo.replace_snapshot(
                DiscoveredSchemaCreate(
                    connectionId=uuid.UUID(src_conn_id),
                    discoveryStatus="completed",
                    discoverySource="catalog",
                    objects=[
                        SchemaObjectInput(
                            objectKey="public.orders",
                            objectName="orders",
                            objectType="table",
                            discoverySource="catalog",
                            fields=[
                                SchemaFieldInput(
                                    fieldPath="order_id",
                                    fieldName="order_id",
                                    nativeType="bigint",
                                    canonicalType="integer",
                                    nullable=False,
                                    isRequired=True,
                                    primaryKey=True,
                                    ordinalPosition=0,
                                    discoverySource="catalog",
                                ),
                                SchemaFieldInput(
                                    fieldPath="updated_at",
                                    fieldName="updated_at",
                                    nativeType="timestamptz",
                                    canonicalType="datetime",
                                    nullable=False,
                                    isRequired=True,
                                    ordinalPosition=1,
                                    discoverySource="catalog",
                                ),
                            ],
                        )
                    ],
                )
            )
            await schema_repo.replace_snapshot(
                DiscoveredSchemaCreate(
                    connectionId=uuid.UUID(dst_conn_id),
                    discoveryStatus="completed",
                    discoverySource="catalog",
                    objects=[
                        SchemaObjectInput(
                            objectKey="warehouse.orders",
                            objectName="orders",
                            objectType="table",
                            discoverySource="catalog",
                            fields=[
                                SchemaFieldInput(
                                    fieldPath="order_id",
                                    fieldName="order_id",
                                    nativeType="bigint",
                                    canonicalType="integer",
                                    nullable=False,
                                    isRequired=True,
                                    primaryKey=True,
                                    ordinalPosition=0,
                                    discoverySource="catalog",
                                ),
                                SchemaFieldInput(
                                    fieldPath="synced_at",
                                    fieldName="synced_at",
                                    nativeType="datetime",
                                    canonicalType="datetime",
                                    nullable=False,
                                    isRequired=True,
                                    ordinalPosition=1,
                                    discoverySource="catalog",
                                ),
                            ],
                        )
                    ],
                )
            )

            # 2. Create & validate mapping via Mapping API
            map_res = client.post(
                "/api/v1/mappings",
                json={
                    "name": f"t06-orders-map-{suffix}",
                    "sourceConnectionId": src_conn_id,
                    "sourceObjectKey": "public.orders",
                    "destinationConnectionId": dst_conn_id,
                    "destinationObjectKey": "warehouse.orders",
                    "rules": [
                        {
                            "sourceFieldPath": "order_id",
                            "destinationFieldPath": "order_id",
                            "mappingType": "direct",
                            "ordinalPosition": 0,
                        },
                        {
                            "sourceFieldPath": "updated_at",
                            "destinationFieldPath": "synced_at",
                            "mappingType": "direct",
                            "ordinalPosition": 1,
                        },
                    ],
                },
            )
            assert map_res.status_code == 201, map_res.text
            mapping_id = map_res.json()["id"]
            map_val = client.post(f"/api/v1/mappings/{mapping_id}/validate")
            assert map_val.status_code == 200
            assert map_val.json()["status"] == "valid"

            # 3. Create pipeline via POST /api/v1/pipelines
            pipe_res = client.post(
                "/api/v1/pipelines",
                json={
                    "name": f"Orders Sync {suffix}",
                    "description": "Orders full upsert",
                    "sourceConnectionId": src_conn_id,
                    "sourceObjectKey": "public.orders",
                    "destinationConnectionId": dst_conn_id,
                    "destinationObjectKey": "warehouse.orders",
                    "mappingId": mapping_id,
                    "syncMode": "full",
                    "syncConfig": {"batchSize": 500},
                    "writeStrategy": "upsert",
                    "writeConfig": {"conflictKeyFields": ["order_id"]},
                },
            )
            assert pipe_res.status_code == 201, pipe_res.text
            pipeline_id = pipe_res.json()["id"]
            assert pipe_res.json()["status"] == "draft"
            assert "super_secret" not in pipe_res.text

            # 4. Validate -> Ready
            val_res = client.post(f"/api/v1/pipelines/{pipeline_id}/validate")
            assert val_res.status_code == 200
            assert val_res.json()["status"] == "ready"

            # 5. Editing mapping rules resets mapping to draft and downgrades ready pipeline
            edit_map = client.put(
                f"/api/v1/mappings/{mapping_id}",
                json={
                    "description": "Removed required field rule",
                    "rules": [
                        {
                            "sourceFieldPath": "order_id",
                            "destinationFieldPath": "order_id",
                            "mappingType": "direct",
                            "ordinalPosition": 0,
                        }
                    ],
                },
            )
            assert edit_map.status_code == 200
            assert edit_map.json()["status"] == "draft"
            recheck = client.get(f"/api/v1/pipelines/{pipeline_id}")
            assert recheck.status_code == 200
            assert recheck.json()["status"] == "draft"
            assert recheck.json()["driftStatus"]["mappingVersionChanged"] is True

            # Re-validate pipeline now -> fails because mapping is draft
            fail_pipe_val = client.post(f"/api/v1/pipelines/{pipeline_id}/validate")
            assert fail_pipe_val.status_code == 200
            assert fail_pipe_val.json()["status"] == "invalid"

            # Invalid pipeline cannot be enabled -> 422
            assert client.post(f"/api/v1/pipelines/{pipeline_id}/enable").status_code == 422

            # Referenced connection/mapping delete restrictions remain enforced (409)
            assert client.delete(f"/api/v1/connections/{src_conn_id}").status_code == 409
            assert client.delete(f"/api/v1/mappings/{mapping_id}").status_code == 409

            # Archive pipeline cleanly -> 200 archived, then immutable
            arch_res = client.post(f"/api/v1/pipelines/{pipeline_id}/archive")
            assert arch_res.status_code == 200
            assert arch_res.json()["status"] == "archived"
            assert (
                client.put(f"/api/v1/pipelines/{pipeline_id}", json={"name": "Nope"}).status_code
                == 409
            )
    finally:
        async with await psycopg.AsyncConnection.connect(db_url) as cleanup_conn:
            if pipeline_id is not None:
                await cleanup_conn.execute("DELETE FROM pipelines WHERE id = %s", (pipeline_id,))
            if mapping_id is not None:
                await cleanup_conn.execute("DELETE FROM mappings WHERE id = %s", (mapping_id,))
            if src_conn_id is not None:
                await cleanup_conn.execute("DELETE FROM connections WHERE id = %s", (src_conn_id,))
            if dst_conn_id is not None:
                await cleanup_conn.execute("DELETE FROM connections WHERE id = %s", (dst_conn_id,))
            await cleanup_conn.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(iso_schema))
            )
            await cleanup_conn.commit()
        await manager.shutdown()
