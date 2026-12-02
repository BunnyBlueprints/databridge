"""Unit, migration, and live PostgreSQL 16 integration tests for Step 02 pipeline foundation."""

from __future__ import annotations

import inspect
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.db.errors import DatabaseConflictError, DatabaseConstraintError
from app.db.migrations import MigrationRunner, discover_migrations
from app.db.pool import DatabaseManager
from app.repositories.connections import ConnectionRepository
from app.repositories.credentials import CredentialRepository
from app.repositories.mappings import MappingRepository
from app.repositories.pipelines import PipelineRepository
from app.schemas.mappings import MappingCreate, MappingRuleInput
from app.schemas.pipelines import (
    PipelineCreate,
    PipelineListResponse,
    PipelineSyncConfig,
    PipelineUpdate,
    PipelineValidationIssue,
    PipelineValidationResponse,
    PipelineValidationSummary,
    PipelineWriteConfig,
)
from app.services.connection_service import ConnectionService
from app.services.credential_encryption import CredentialEncryptionService, SqlStoredCredentials

_TEST_DB_URL = os.environ.get("DATABRIDGE_TEST_DATABASE_URL", "")
_TEST_MASTER_KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _sample_settings(database_url: str = _TEST_DB_URL) -> Settings:
    return Settings(
        database_url=(  # type: ignore[arg-type]
            database_url or "postgresql://postgres:postgres@127.0.0.1:5432/databridge"
        ),
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
    )


def _create_full_pipeline_payload(
    *,
    name: str,
    src_id: uuid.UUID | None = None,
    dst_id: uuid.UUID | None = None,
    mapping_id: uuid.UUID | None = None,
) -> PipelineCreate:
    return PipelineCreate(
        name=name,
        description="Hourly full snapshot sync",
        sourceConnectionId=src_id or uuid.uuid4(),
        sourceObjectKey="public.customers",
        destinationConnectionId=dst_id or uuid.uuid4(),
        destinationObjectKey="customers_target",
        mappingId=mapping_id or uuid.uuid4(),
        syncMode="full",
        syncConfig=PipelineSyncConfig(
            batchSize=1000,
            batchTimeoutSeconds=45.0,
            maxRetries=2,
        ),
        writeStrategy="insert_only",
        writeConfig=PipelineWriteConfig(
            conflictBehavior="skip",
            commitPerBatch=True,
        ),
    )


def test_pipeline_create_accepts_full_and_incremental_upsert_configs() -> None:
    full_payload = _create_full_pipeline_payload(name="Customers Full")
    assert full_payload.syncMode == "full"
    assert full_payload.writeStrategy == "insert_only"
    assert full_payload.syncConfig.cursorFieldPath is None

    incr_payload = PipelineCreate(
        name="Orders Incremental",
        sourceConnectionId=uuid.uuid4(),
        sourceObjectKey="public.orders",
        destinationConnectionId=uuid.uuid4(),
        destinationObjectKey="orders_dw",
        mappingId=uuid.uuid4(),
        syncMode="incremental",
        syncConfig=PipelineSyncConfig(
            batchSize=500,
            batchTimeoutSeconds=30.0,
            maxRetries=3,
            cursorFieldPath="updated_at",
            cursorStrategy="timestamp",
            lookbackWindowSeconds=300,
            initialCursorValue="2026-11-01T00:00:00Z",
        ),
        writeStrategy="upsert",
        writeConfig=PipelineWriteConfig(
            conflictKeyFields=["order_id"],
            conflictBehavior="fail",
            commitPerBatch=True,
        ),
    )
    assert incr_payload.syncMode == "incremental"
    assert incr_payload.writeStrategy == "upsert"
    assert incr_payload.syncConfig.cursorFieldPath == "updated_at"
    assert incr_payload.writeConfig.conflictKeyFields == ["order_id"]


@pytest.mark.parametrize(
    ("overrides", "expected_msg_fragment"),
    [
        ({"syncMode": "cdc"}, "Input should be 'full' or 'incremental'"),
        ({"writeStrategy": "replace_dataset"}, "Input should be 'insert_only' or 'upsert'"),
        (
            {
                "syncMode": "full",
                "syncConfig": {
                    "cursorFieldPath": "updated_at",
                    "cursorStrategy": "timestamp",
                },
            },
            "Full sync mode must not specify incremental cursorFieldPath",
        ),
        (
            {
                "syncMode": "full",
                "syncConfig": {
                    "initialCursorValue": "2026-01-01T00:00:00Z",
                },
            },
            "Full sync mode must not specify initialCursorValue",
        ),
        (
            {
                "syncMode": "incremental",
                "syncConfig": {"batchSize": 250},
            },
            "Incremental sync mode requires both cursorFieldPath and cursorStrategy",
        ),
        (
            {
                "syncMode": "incremental",
                "syncConfig": {
                    "cursorFieldPath": "seq_id",
                    "cursorStrategy": "monotonic_id",
                    "lookbackWindowSeconds": 60,
                },
            },
            "lookbackWindowSeconds > 0 is only supported with cursorStrategy 'timestamp'",
        ),
        (
            {
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": []},
            },
            "Upsert write strategy requires at least one conflictKeyFields entry",
        ),
        (
            {
                "writeStrategy": "upsert",
                "writeConfig": {"conflictKeyFields": ["password"]},
            },
            "forbidden key 'password'",
        ),
        (
            {
                "syncMode": "incremental",
                "syncConfig": {
                    "cursorFieldPath": "expression",
                    "cursorStrategy": "timestamp",
                },
            },
            "is not permitted",
        ),
        (
            {
                "syncMode": "incremental",
                "syncConfig": {
                    "cursorFieldPath": "updated_at",
                    "cursorStrategy": "timestamp",
                    "initialCursorValue": "https://user:secret@example.com/cursor",
                },
            },
            "must not contain URI credentials",
        ),
    ],
)
def test_pipeline_create_rejects_invalid_configurations(
    overrides: dict[str, Any],
    expected_msg_fragment: str,
) -> None:
    base: dict[str, Any] = {
        "name": "Validation Reject Case",
        "sourceConnectionId": uuid.uuid4(),
        "sourceObjectKey": "public.customers",
        "destinationConnectionId": uuid.uuid4(),
        "destinationObjectKey": "customers_dw",
        "mappingId": uuid.uuid4(),
        "syncMode": "full",
        "syncConfig": {},
        "writeStrategy": "insert_only",
        "writeConfig": {},
    }
    base.update(overrides)
    with pytest.raises(ValidationError) as exc_info:
        PipelineCreate.model_validate(base)
    assert expected_msg_fragment in str(exc_info.value)


def test_pipeline_create_rejects_identical_source_and_destination_endpoint_object() -> None:
    shared_conn_id = uuid.uuid4()
    with pytest.raises(ValidationError, match="identical connection and object key"):
        PipelineCreate(
            name="Self Loop",
            sourceConnectionId=shared_conn_id,
            sourceObjectKey="public.customers",
            destinationConnectionId=shared_conn_id,
            destinationObjectKey="public.customers",
            mappingId=uuid.uuid4(),
            syncMode="full",
            writeStrategy="insert_only",
        )


@pytest.mark.parametrize(
    ("field_name", "field_value"),
    [
        ("id", str(uuid.uuid4())),
        ("status", "ready"),
        ("isEnabled", True),
        ("pipelineVersion", 9),
        ("archivedAt", "2026-11-27T00:00:00Z"),
        ("createdAt", "2026-11-27T00:00:00Z"),
        ("updatedAt", "2026-11-27T00:00:00Z"),
        ("validationSummary", {"isValid": True}),
    ],
)
def test_pipeline_create_and_update_forbid_server_managed_fields(
    field_name: str,
    field_value: Any,
) -> None:
    create_payload: dict[str, Any] = {
        "name": "Strict Boundary",
        "sourceConnectionId": uuid.uuid4(),
        "sourceObjectKey": "public.users",
        "destinationConnectionId": uuid.uuid4(),
        "destinationObjectKey": "users_dw",
        "mappingId": uuid.uuid4(),
        "syncMode": "full",
        "writeStrategy": "insert_only",
        field_name: field_value,
    }
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PipelineCreate.model_validate(create_payload)

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PipelineUpdate.model_validate({"name": "Updated", field_name: field_value})


def test_pipeline_response_and_validation_contracts_strictness() -> None:
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    summary = PipelineValidationSummary(
        isValid=False,
        errorCount=1,
        warningCount=0,
        issues=[
            PipelineValidationIssue(
                severity="error",
                code="MAPPING_INVALID",
                message="Mapping must be valid before enabling pipeline.",
                fieldPath="mappingId",
            )
        ],
        validatedAt=now,
    )
    list_resp = PipelineListResponse(items=[], total=0, limit=50, offset=0)
    assert list_resp.total == 0
    val_resp = PipelineValidationResponse(
        pipelineId=uuid.uuid4(),
        pipelineVersion=1,
        status="invalid",
        validationSummary=summary,
    )
    assert val_resp.status == "invalid"
    assert val_resp.validationSummary.issues[0].code == "MAPPING_INVALID"


def test_pipeline_repository_isolation_and_sql_hygiene() -> None:
    repo_source = inspect.getsource(PipelineRepository)
    assert "connection_credentials" not in repo_source
    assert "CredentialEncryptionService" not in repo_source
    assert "encrypt(" not in repo_source
    assert "decrypt(" not in repo_source
    assert "sync_runs" not in repo_source
    assert "sync_checkpoints" not in repo_source
    # Confirm dynamic SQL string interpolation is limited to fixed column/placeholder constants.
    assert 'f"SELECT' not in repo_source and 'f"UPDATE' not in repo_source


def test_migration_0005_sql_is_forward_only_and_contains_required_constraints() -> None:
    migrations = discover_migrations()
    mig_0005 = next(m for m in migrations if m.version == "0005")
    assert mig_0005.label == "0005_create_pipelines"
    sql = mig_0005.path.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS pipelines" in sql
    assert "ON DELETE RESTRICT" in sql
    assert "uq_pipelines_lower_name" in sql
    assert "sync_mode IN ('full', 'incremental')" in sql
    assert "write_strategy IN ('insert_only', 'upsert')" in sql
    assert "status IN ('draft', 'ready', 'invalid', 'disabled', 'archived')" in sql
    assert "ck_pipelines_enabled_status_consistency" in sql
    assert "ck_pipelines_archived_timestamp" in sql
    assert "ck_pipelines_distinct_same_object" in sql
    assert "sync_runs" not in sql
    assert "sync_checkpoints" not in sql


@pytest.mark.anyio
async def test_pipeline_repository_missing_record_returns_none() -> None:
    class _EmptyCursor:
        rowcount = 0

        async def fetchone(self) -> None:
            return None

    class _TxCtx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_args: object) -> bool:
            return False

    class _EmptyConn:
        async def execute(self, _sql: str, _params: tuple[Any, ...] = ()) -> _EmptyCursor:
            return _EmptyCursor()

        def transaction(self) -> _TxCtx:
            return _TxCtx()

    class _EmptyPool:
        class _Ctx:
            async def __aenter__(self) -> _EmptyConn:
                return _EmptyConn()

            async def __aexit__(self, *_args: object) -> bool:
                return False

        async def open(self, **_kw: object) -> None:
            return None

        async def close(self) -> None:
            return None

        def connection(self, **_kw: object) -> _Ctx:
            return self._Ctx()

    manager = DatabaseManager(_sample_settings(), pool_factory=lambda **_kw: _EmptyPool())
    await manager.startup()
    repo = PipelineRepository(manager)
    missing_id = str(uuid.uuid4())
    assert await repo.get_by_id(missing_id) is None
    assert await repo.update(missing_id, PipelineUpdate(name="Renamed")) is None
    assert await repo.set_enabled(missing_id, enabled=False) is None
    assert await repo.archive(missing_id) is None
    await manager.shutdown()


@pytest.mark.anyio
@pytest.mark.skipif(
    not _TEST_DB_URL,
    reason="DATABRIDGE_TEST_DATABASE_URL is not set; skipping live PostgreSQL 16 pipeline tests.",
)
async def test_step02_pipeline_foundation_end_to_end_live_postgres() -> None:
    settings = _sample_settings(_TEST_DB_URL)

    # 1. Verify fresh upgrade 0004 -> 0005 and idempotency inside an isolated schema.
    all_migrations = discover_migrations()
    assert [m.version for m in all_migrations[:5]] == ["0001", "0002", "0003", "0004", "0005"]
    isolated_schema = f"step02_pipe_mig_{uuid.uuid4().hex[:8]}"
    assert re.fullmatch(r"[a-z0-9_]+", isolated_schema) is not None

    async with await psycopg.AsyncConnection.connect(_TEST_DB_URL) as setup_conn:
        await setup_conn.execute(f"CREATE SCHEMA {isolated_schema}")
        await setup_conn.execute(f"SET search_path TO {isolated_schema}")
        await setup_conn.execute(
            """
            CREATE TABLE schema_migrations (
                version VARCHAR(64) PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for mig in all_migrations[:4]:
            await setup_conn.execute(mig.path.read_text(encoding="utf-8"))
        # Apply 0005 on top of 0004 and re-apply to confirm idempotent DDL.
        mig_0005_sql = all_migrations[4].path.read_text(encoding="utf-8")
        await setup_conn.execute(mig_0005_sql)
        await setup_conn.execute(mig_0005_sql)
        await setup_conn.execute(f"DROP SCHEMA {isolated_schema} CASCADE")
        await setup_conn.commit()

    # 2. Run MigrationRunner against main test DB and verify version >= 0005.
    manager = DatabaseManager(settings)
    await manager.startup()
    src_conn_id = str(uuid.uuid4())
    dst_conn_id = str(uuid.uuid4())
    mapping_id: str | None = None
    pipeline_ids: list[str] = []

    try:
        runner = MigrationRunner(manager)
        await runner.apply_pending()
        assert await runner.apply_pending() == []
        status = await runner.status()
        assert int(status.current_version or "0") >= 5

        conn_repo = ConnectionRepository(manager)
        cred_repo = CredentialRepository(manager)
        mapping_repo = MappingRepository(manager)
        pipeline_repo = PipelineRepository(manager)
        enc_svc = CredentialEncryptionService.from_settings(settings)
        conn_svc = ConnectionService(
            connection_repo=conn_repo,
            credential_repo=cred_repo,
            encryption_service=enc_svc,
            connection_test_service=None,  # type: ignore[arg-type]
        )

        suffix = uuid.uuid4().hex[:8]
        await conn_repo.create(
            connection_id=src_conn_id,
            name=f"pipe-src-{suffix}",
            connector_type="PostgreSQL",
            description="Pipeline test source DB",
            endpoint="db.src.internal:5432/app",
            config={"host": "db.src.internal", "port": 5432, "database": "app"},
            auth_configured=True,
            status="Disconnected",
        )
        await cred_repo.upsert(
            connection_id=src_conn_id,
            encrypted=enc_svc.encrypt(
                connection_id=src_conn_id,
                connector_type="PostgreSQL",
                credentials=SqlStoredCredentials(
                    username="pipe_user",
                    password="pipe_secret_password",  # type: ignore[arg-type]
                ),
            ),
        )
        await conn_repo.create(
            connection_id=dst_conn_id,
            name=f"pipe-dst-{suffix}",
            connector_type="MySQL",
            description="Pipeline test dest DB",
            endpoint="db.dst.internal:3306/dw",
            config={"host": "db.dst.internal", "port": 3306, "database": "dw"},
            auth_configured=False,
            status="Disconnected",
        )

        created_mapping = await mapping_repo.create(
            MappingCreate(
                name=f"Pipeline Mapping {suffix}",
                description="Source to destination field rules",
                sourceConnectionId=uuid.UUID(src_conn_id),
                sourceObjectKey="public.customers",
                destinationConnectionId=uuid.UUID(dst_conn_id),
                destinationObjectKey="customers_dw",
                status="draft",
                rules=[
                    MappingRuleInput(
                        mappingType="direct",
                        sourceFieldPath="id",
                        destinationFieldPath="customer_id",
                        ordinalPosition=0,
                    ),
                    MappingRuleInput(
                        mappingType="direct",
                        sourceFieldPath="email",
                        destinationFieldPath="email_addr",
                        ordinalPosition=1,
                    ),
                ],
            )
        )
        mapping_id = str(created_mapping.id)

        # 3. Create initial pipeline -> defaults to status='draft', isEnabled=True, version=1.
        created = await pipeline_repo.create(
            _create_full_pipeline_payload(
                name=f"Customers Sync {suffix}",
                src_id=uuid.UUID(src_conn_id),
                dst_id=uuid.UUID(dst_conn_id),
                mapping_id=uuid.UUID(mapping_id),
            )
        )
        pipeline_id = str(created.id)
        pipeline_ids.append(pipeline_id)

        assert created.status == "draft"
        assert created.isEnabled is True
        assert created.pipelineVersion == 1
        assert created.archivedAt is None
        assert created.validationSummary is None

        # Duplicate case-insensitive name -> DUPLICATE_PIPELINE.
        with pytest.raises(DatabaseConflictError) as dup_exc:
            await pipeline_repo.create(
                _create_full_pipeline_payload(
                    name=f"  customers sync {suffix.upper()}  ",
                    src_id=uuid.UUID(src_conn_id),
                    dst_id=uuid.UUID(dst_conn_id),
                    mapping_id=uuid.UUID(mapping_id),
                )
            )
        assert dup_exc.value.error_code == "DUPLICATE_PIPELINE"

        # 4. Get by ID & filtered listing.
        fetched = await pipeline_repo.get_by_id(pipeline_id)
        assert fetched is not None
        assert fetched.id == created.id
        assert fetched.syncConfig.batchSize == 1000

        items, total = await pipeline_repo.list_pipelines(
            source_connection_id=src_conn_id,
            destination_connection_id=dst_conn_id,
            mapping_id=mapping_id,
            status_filter="draft",
            is_enabled=True,
            search_query="Customers",
        )
        assert total == 1
        assert items[0].id == created.id

        # 5. Update validation outcome to 'ready' at v1, then partial update bumps v1 -> v2
        #    and resets status='draft' + clears stale validation metadata.
        ready = await pipeline_repo.update_validation_outcome(
            pipeline_id,
            status="ready",
            expected_pipeline_version=1,
            validated_mapping_version=1,
            validated_source_fingerprint="a" * 64,
            validated_destination_fingerprint="b" * 64,
            validation_summary=PipelineValidationSummary(
                isValid=True,
                errorCount=0,
                warningCount=0,
                issues=[],
                validatedAt=datetime(2026, 11, 27, 12, 30, tzinfo=UTC),
            ),
        )
        assert ready is not None
        assert ready.status == "ready"
        assert ready.lastValidatedMappingVersion == 1
        assert ready.lastValidatedSourceFingerprint == "a" * 64

        updated_v2 = await pipeline_repo.update(
            pipeline_id,
            PipelineUpdate(
                description="Switched to incremental upsert",
                syncMode="incremental",
                syncConfig=PipelineSyncConfig(
                    batchSize=250,
                    cursorFieldPath="updated_at",
                    cursorStrategy="timestamp",
                    lookbackWindowSeconds=120,
                ),
                writeStrategy="upsert",
                writeConfig=PipelineWriteConfig(
                    conflictKeyFields=["customer_id"],
                    conflictBehavior="fail",
                ),
                expectedVersion=1,
            ),
        )
        assert updated_v2 is not None
        assert updated_v2.pipelineVersion == 2
        assert updated_v2.status == "draft"
        assert updated_v2.isEnabled is True
        assert updated_v2.syncMode == "incremental"
        assert updated_v2.writeStrategy == "upsert"
        assert updated_v2.lastValidatedMappingVersion is None
        assert updated_v2.lastValidatedSourceFingerprint is None
        assert updated_v2.validationSummary is None
        assert updated_v2.name == created.name

        # Merged update invalid combination (switch back to full while incremental cursor remains).
        with pytest.raises(DatabaseConstraintError):
            await pipeline_repo.update(
                pipeline_id,
                PipelineUpdate(syncMode="full", expectedVersion=2),
            )
        after_invalid_update = await pipeline_repo.get_by_id(pipeline_id)
        assert after_invalid_update is not None
        assert after_invalid_update.pipelineVersion == 2
        assert after_invalid_update.syncMode == "incremental"

        # 6. Optimistic concurrency conflict check (stale expectedVersion=1 -> 409 conflict).
        with pytest.raises(DatabaseConflictError) as ver_exc:
            await pipeline_repo.update(
                pipeline_id,
                PipelineUpdate(name=f"Stale Update {suffix}", expectedVersion=1),
            )
        assert ver_exc.value.error_code == "PIPELINE_VERSION_CONFLICT"

        with pytest.raises(DatabaseConflictError) as val_ver_exc:
            await pipeline_repo.update_validation_outcome(
                pipeline_id,
                status="ready",
                expected_pipeline_version=1,
                validation_summary=PipelineValidationSummary(
                    isValid=True,
                    errorCount=0,
                    warningCount=0,
                    issues=[],
                    validatedAt=datetime.now(UTC),
                ),
            )
        assert val_ver_exc.value.error_code == "PIPELINE_VERSION_CONFLICT"

        # 7. Disable preserves disabled status across partial config updates; re-enable -> draft.
        disabled_v3 = await pipeline_repo.set_enabled(
            pipeline_id,
            enabled=False,
            expected_version=2,
        )
        assert disabled_v3 is not None
        assert disabled_v3.pipelineVersion == 3
        assert disabled_v3.isEnabled is False
        assert disabled_v3.status == "disabled"

        disabled_edit_v4 = await pipeline_repo.update(
            pipeline_id,
            PipelineUpdate(description="Edited while disabled", expectedVersion=3),
        )
        assert disabled_edit_v4 is not None
        assert disabled_edit_v4.pipelineVersion == 4
        assert disabled_edit_v4.isEnabled is False
        assert disabled_edit_v4.status == "disabled"

        reenabled_v5 = await pipeline_repo.set_enabled(
            pipeline_id,
            enabled=True,
            expected_version=4,
        )
        assert reenabled_v5 is not None
        assert reenabled_v5.pipelineVersion == 5
        assert reenabled_v5.isEnabled is True
        assert reenabled_v5.status == "draft"

        # 8. Transaction rollback integrity inside DB tx.
        with pytest.raises(DatabaseConstraintError):
            async with pipeline_repo.transaction() as tx_conn:
                await tx_conn.execute(
                    "UPDATE pipelines SET name = %s WHERE id = %s",
                    (f"Rolled Back {suffix}", pipeline_id),
                )
                await tx_conn.execute(
                    "UPDATE pipelines SET status = %s WHERE id = %s",
                    ("invalid_db_status", pipeline_id),
                )
        still_v5 = await pipeline_repo.get_by_id(pipeline_id)
        assert still_v5 is not None
        assert still_v5.name == created.name
        assert still_v5.pipelineVersion == 5

        # 9. Referential integrity: RESTRICT protects connections and mapping while referenced.
        assert await pipeline_repo.count_by_connection_id(src_conn_id) == 1
        assert await pipeline_repo.count_by_connection_id(dst_conn_id) == 1
        assert await pipeline_repo.count_by_mapping_id(mapping_id) == 1

        with pytest.raises(DatabaseConflictError) as src_del_exc:
            await conn_svc.delete_connection(src_conn_id)
        assert src_del_exc.value.error_code == "CONNECTION_IN_USE"

        with pytest.raises(DatabaseConflictError) as dst_del_exc:
            await conn_svc.delete_connection(dst_conn_id)
        assert dst_del_exc.value.error_code == "CONNECTION_IN_USE"

        with pytest.raises(DatabaseConflictError) as map_del_exc:
            await mapping_repo.delete(mapping_id)
        assert map_del_exc.value.error_code == "MAPPING_IN_USE"

        # Verify encrypted source credentials remained completely untouched.
        cred_row = await cred_repo.get_by_connection_id(src_conn_id)
        assert cred_row is not None
        decrypted = enc_svc.decrypt(
            connection_id=src_conn_id,
            connector_type="PostgreSQL",
            encrypted=cred_row.encrypted,
        )
        assert isinstance(decrypted, SqlStoredCredentials)
        assert decrypted.password.get_secret_value() == "pipe_secret_password"

        # 10. Archive lifecycle: excludes from default listing & rejects further mutations.
        archived_v6 = await pipeline_repo.archive(pipeline_id, expected_version=5)
        assert archived_v6 is not None
        assert archived_v6.pipelineVersion == 6
        assert archived_v6.status == "archived"
        assert archived_v6.isEnabled is False
        assert archived_v6.archivedAt is not None

        default_items, default_total = await pipeline_repo.list_pipelines(
            mapping_id=mapping_id,
        )
        assert default_total == 0
        assert default_items == []

        incl_items, incl_total = await pipeline_repo.list_pipelines(
            mapping_id=mapping_id,
            include_archived=True,
        )
        assert incl_total == 1
        assert incl_items[0].status == "archived"

        with pytest.raises(DatabaseConflictError) as arch_upd_exc:
            await pipeline_repo.update(
                pipeline_id,
                PipelineUpdate(name="Cannot Mutate Archived"),
            )
        assert arch_upd_exc.value.error_code == "ARCHIVED_PIPELINE"

        with pytest.raises(DatabaseConflictError) as arch_en_exc:
            await pipeline_repo.set_enabled(pipeline_id, enabled=True)
        assert arch_en_exc.value.error_code == "ARCHIVED_PIPELINE"

        with pytest.raises(DatabaseConflictError) as arch_val_exc:
            await pipeline_repo.update_validation_outcome(
                pipeline_id,
                status="ready",
                validation_summary=PipelineValidationSummary(
                    isValid=True,
                    errorCount=0,
                    warningCount=0,
                    issues=[],
                    validatedAt=datetime.now(UTC),
                ),
            )
        assert arch_val_exc.value.error_code == "ARCHIVED_PIPELINE"
    finally:
        # Clean up in dependency order: pipelines -> mapping -> connections.
        async with manager.connection() as cleanup_conn:
            for pid in pipeline_ids:
                await cleanup_conn.execute("DELETE FROM pipelines WHERE id = %s", (pid,))
            if mapping_id is not None:
                await cleanup_conn.execute("DELETE FROM mappings WHERE id = %s", (mapping_id,))
            await cleanup_conn.execute("DELETE FROM connections WHERE id = %s", (src_conn_id,))
            await cleanup_conn.execute("DELETE FROM connections WHERE id = %s", (dst_conn_id,))
            await cleanup_conn.commit()
        await manager.shutdown()
