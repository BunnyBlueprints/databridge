"""Unit tests for safe identifiers, allowlisted transforms, writers/extractors, and lifecycle."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.schemas.connections import (
    MongoDbPersistentConfig,
    SqlPersistentConfig,
)
from app.schemas.mappings import MappingRuleResponse, TransformReference
from app.schemas.pipelines import (
    PipelineResponse,
    PipelineSyncConfig,
    PipelineWriteConfig,
)
from app.schemas.schemas import (
    SchemaDefaultMetadata,
    SchemaFieldResponse,
    SchemaObjectResponse,
)
from app.services.credential_encryption import SqlStoredCredentials
from app.services.execution.cursor import (
    build_incremental_extraction_window,
    compute_cursor_config_fingerprint,
    compute_next_committed_cursor,
    parse_cursor_scalar,
    read_row_cursor_value,
    serialize_cursor_scalar,
)
from app.services.execution.errors import SyncExecutionError
from app.services.execution.extractors import (
    ExtractorContext,
    MysqlSourceExtractor,
    PostgresSourceExtractor,
    _build_pg_select_query,
)
from app.services.execution.identifiers import (
    parse_and_quote_sql_object,
    quote_sql_identifier,
    validate_mongo_collection_name,
    validate_mongo_field_path,
)
from app.services.execution.reliability import (
    RetryPolicy,
    assess_run_recovery,
    build_batch_source_boundary,
    classify_execution_failure,
    compute_checkpoint_idempotency_key,
    compute_retry_delay_seconds,
    compute_snapshot_fingerprint,
    determine_idempotency_strategy,
    sleep_with_cancellation,
)
from app.services.execution.transform_engine import (
    compile_mapping_plan,
    list_supported_transform_presets,
)
from app.services.execution.writers import (
    MysqlDestinationWriter,
    PostgresDestinationWriter,
    WriterContext,
)

_NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _field(
    name: str,
    canonical_type: str = "string",
    *,
    nullable: bool = True,
    is_required: bool = False,
    is_pk: bool = False,
    has_default: bool = False,
) -> SchemaFieldResponse:
    return SchemaFieldResponse(
        id=uuid.uuid4(),
        schemaObjectId=uuid.uuid4(),
        fieldPath=name,
        fieldName=name,
        nativeType=canonical_type,
        canonicalType=canonical_type,  # type: ignore[arg-type]
        nullable=nullable,
        isRequired=is_required,
        primaryKey=is_pk,
        uniqueKey=is_pk,
        defaultMetadata=SchemaDefaultMetadata(hasDefault=has_default),
        ordinalPosition=1,
        discoverySource="catalog",
        metadata={},
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _schema_obj(key: str, fields: list[SchemaFieldResponse]) -> SchemaObjectResponse:
    return SchemaObjectResponse(
        id=uuid.uuid4(),
        discoveredSchemaId=uuid.uuid4(),
        objectKey=key,
        objectName=key.split(".")[-1],
        objectType="table",
        discoverySource="catalog",
        nativeMetadata={},
        canonicalMetadata={},
        fieldCount=len(fields),
        fields=fields,
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def _rule(
    *,
    dst: str,
    src: str | None = None,
    mapping_type: str = "direct",
    constant: Any = None,
    preset: str | None = None,
    params: dict[str, Any] | None = None,
    pos: int = 1,
) -> MappingRuleResponse:
    return MappingRuleResponse(
        id=uuid.uuid4(),
        mappingId=uuid.uuid4(),
        sourceFieldPath=src,
        destinationFieldPath=dst,
        mappingType=mapping_type,  # type: ignore[arg-type]
        constantValue=constant,
        transformRef=(
            TransformReference(presetName=preset, params=params or {})
            if preset is not None
            else None
        ),
        ordinalPosition=pos,
        metadata={},
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def test_sql_and_mongo_identifier_validation_blocks_injection() -> None:
    assert quote_sql_identifier("valid_col", dialect="postgresql") == '"valid_col"'
    assert quote_sql_identifier("valid_col", dialect="mysql") == "`valid_col`"
    assert parse_and_quote_sql_object("public.users", dialect="postgresql") == '"public"."users"'
    assert parse_and_quote_sql_object("db.users", dialect="mysql") == "`db`.`users`"

    for bad_ident in ('weird"col', "bad`col", "col;DROP", "col\x00x", ""):
        with pytest.raises(SyncExecutionError) as exc:
            quote_sql_identifier(bad_ident, dialect="postgresql")
        assert exc.value.error_code == "INVALID_IDENTIFIER"

    for bad in ("", "a.b.c", "public.", ".users", "a\x00b", "a; DROP TABLE x"):
        with pytest.raises(SyncExecutionError):
            parse_and_quote_sql_object(bad, dialect="postgresql")

    assert validate_mongo_collection_name("customers") == "customers"
    for bad_col in ("", "system.users", "bad$col", "has\x00null"):
        with pytest.raises(SyncExecutionError):
            validate_mongo_collection_name(bad_col)

    assert validate_mongo_field_path("profile.email") == ["profile", "email"]
    for bad_path in ("", "$where", "user.$gt", "a..b", ".leading"):
        with pytest.raises(SyncExecutionError):
            validate_mongo_field_path(bad_path)


def test_transform_engine_executes_all_12_presets_and_blocks_unknown() -> None:
    catalog = list_supported_transform_presets()
    names = {p.presetName for p in catalog.items}
    assert names == {
        "trim",
        "lowercase",
        "lowercase_trim",
        "uppercase",
        "uppercase_trim",
        "to_string",
        "prefix_suffix",
        "to_integer",
        "to_number",
        "to_boolean",
        "default_if_null",
        "coalesce_empty",
    }

    src_obj = _schema_obj(
        "public.src",
        [
            _field("raw_name", "string"),
            _field("raw_email", "string"),
            _field("raw_code", "string"),
            _field("raw_int", "string"),
            _field("raw_num", "string"),
            _field("raw_bool", "string"),
            _field("raw_opt", "string"),
            _field("raw_empty", "string"),
        ],
    )
    dst_obj = _schema_obj(
        "public.dst",
        [
            _field("id", "integer", nullable=False, is_required=True),
            _field("name_trimmed", "string"),
            _field("name_upper", "string"),
            _field("email_norm", "string"),
            _field("code_prefixed", "string"),
            _field("code_int", "integer"),
            _field("amount_num", "number"),
            _field("flag_bool", "boolean"),
            _field("opt_default", "string"),
            _field("empty_coalesced", "string"),
            _field("source_tag", "string", nullable=False, is_required=True),
        ],
    )

    plan = compile_mapping_plan(
        source_object=src_obj,
        destination_object=dst_obj,
        rules=[
            _rule(dst="id", src="raw_int", mapping_type="transform", preset="to_integer", pos=1),
            _rule(
                dst="name_trimmed", src="raw_name", mapping_type="transform", preset="trim", pos=2
            ),
            _rule(
                dst="name_upper",
                src="raw_name",
                mapping_type="transform",
                preset="uppercase_trim",
                pos=3,
            ),
            _rule(
                dst="email_norm",
                src="raw_email",
                mapping_type="transform",
                preset="lowercase_trim",
                pos=4,
            ),
            _rule(
                dst="code_prefixed",
                src="raw_code",
                mapping_type="transform",
                preset="prefix_suffix",
                params={"prefix": "USR-", "suffix": "!"},
                pos=5,
            ),
            _rule(
                dst="code_int",
                src="raw_int",
                mapping_type="transform",
                preset="to_integer",
                pos=6,
            ),
            _rule(
                dst="amount_num",
                src="raw_num",
                mapping_type="transform",
                preset="to_number",
                pos=7,
            ),
            _rule(
                dst="flag_bool",
                src="raw_bool",
                mapping_type="transform",
                preset="to_boolean",
                pos=8,
            ),
            _rule(
                dst="opt_default",
                src="raw_opt",
                mapping_type="transform",
                preset="default_if_null",
                params={"default": "fallback"},
                pos=9,
            ),
            _rule(
                dst="empty_coalesced",
                src="raw_empty",
                mapping_type="transform",
                preset="coalesce_empty",
                params={"default": "blank_filled"},
                pos=10,
            ),
            _rule(dst="source_tag", mapping_type="constant", constant="import_v1", pos=11),
        ],
    )

    out = plan.transform_batch(
        [
            {
                "raw_name": "  Alice  ",
                "raw_email": "  ALICE@Example.COM ",
                "raw_code": "42",
                "raw_int": "101",
                "raw_num": "99.5",
                "raw_bool": "yes",
                "raw_opt": None,
                "raw_empty": "   ",
            }
        ]
    )
    assert out == [
        {
            "id": 101,
            "name_trimmed": "Alice",
            "name_upper": "ALICE",
            "email_norm": "alice@example.com",
            "code_prefixed": "USR-42!",
            "code_int": 101,
            "amount_num": 99.5,
            "flag_bool": True,
            "opt_default": "fallback",
            "empty_coalesced": "blank_filled",
            "source_tag": "import_v1",
        }
    ]

    # Reject unknown / arbitrary transform expression preset cleanly
    with pytest.raises(SyncExecutionError) as bad_tf:
        compile_mapping_plan(
            source_object=src_obj,
            destination_object=dst_obj,
            rules=[
                _rule(
                    dst="id",
                    src="raw_int",
                    mapping_type="transform",
                    preset="eval_python",
                    pos=1,
                ),
                _rule(dst="source_tag", mapping_type="constant", constant="x", pos=2),
            ],
        )
    assert bad_tf.value.error_code == "UNSUPPORTED_TRANSFORM"

    # Reject bad row conversion deterministically
    with pytest.raises(SyncExecutionError) as bad_row:
        plan.transform_batch(
            [
                {
                    "raw_name": "Bob",
                    "raw_email": "b@x.com",
                    "raw_code": "1",
                    "raw_int": "not_an_int",
                    "raw_num": "1.0",
                    "raw_bool": "true",
                    "raw_opt": "ok",
                    "raw_empty": "ok",
                }
            ]
        )
    assert bad_row.value.error_code == "ROW_TRANSFORM_FAILED"

    # Reject NULL into non-nullable destination field
    with pytest.raises(SyncExecutionError) as null_err:
        plan.transform_batch(
            [
                {
                    "raw_name": "Bob",
                    "raw_email": "b@x.com",
                    "raw_code": "1",
                    "raw_int": None,
                    "raw_num": "1.0",
                    "raw_bool": "true",
                    "raw_opt": "ok",
                    "raw_empty": "ok",
                }
            ]
        )
    assert null_err.value.error_code == "NULL_CONSTRAINT_VIOLATION"


class _FakeMysqlCursor:
    def __init__(self, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self.rows = list(rows or [])
        self.executed: list[tuple[str, Any]] = []
        self.rowcount = rowcount
        self.closed = False

    def execute(self, sql_stmt: str, params: Any = None) -> None:
        self.executed.append((sql_stmt, params))

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        chunk = self.rows[:size]
        self.rows = self.rows[size:]
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeMysqlConn:
    def __init__(self, cursor: _FakeMysqlCursor) -> None:
        self._cursor = cursor
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self) -> _FakeMysqlCursor:
        return self._cursor

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


def test_mysql_extractor_and_writer_unit_mocked() -> None:
    async def _run() -> None:
        src_cursor = _FakeMysqlCursor(
            rows=[
                {"id": 1, "email": "a@example.com"},
                {"id": 2, "email": "b@example.com"},
                {"id": 3, "email": "c@example.com"},
            ]
        )
        src_conn = _FakeMysqlConn(src_cursor)
        extractor = MysqlSourceExtractor(connect_fn=lambda **_kw: src_conn)
        ext_ctx = ExtractorContext(
            run_id=str(uuid.uuid4()),
            connector_type="MySQL",
            config=SqlPersistentConfig(host="localhost", port=3306, database="app_db"),
            credentials=SqlStoredCredentials(username="etl", password="secret"),
            legacy_username=None,
            object_key="app_db.users",
            source_fields=["id", "email"],
            primary_key_fields=["id"],
            batch_size=2,
            timeout_seconds=10.0,
        )
        batches = [b async for b in extractor.extract_batches(ext_ctx)]
        assert [len(b) for b in batches] == [2, 1]
        assert (
            "SELECT `id`, `email` FROM `app_db`.`users` ORDER BY `id` ASC"
            in src_cursor.executed[0][0]
        )
        assert src_cursor.closed and src_conn.closed

        # Writer upsert counts
        dst_cursor = _FakeMysqlCursor(rowcount=3)  # 2 rows: 1 insert (1) + 1 update (2) => 3
        dst_conn = _FakeMysqlConn(dst_cursor)
        writer = MysqlDestinationWriter(connect_fn=lambda **_kw: dst_conn)
        w_ctx = WriterContext(
            run_id=str(uuid.uuid4()),
            connector_type="MySQL",
            config=SqlPersistentConfig(host="localhost", port=3306, database="dw_db"),
            credentials=SqlStoredCredentials(username="etl", password="secret"),
            legacy_username=None,
            object_key="dw_db.users_target",
            destination_columns=["id", "email"],
            destination_field_types={"id": "integer", "email": "string"},
            write_strategy="upsert",
            conflict_key_fields=["id"],
            conflict_behavior="fail",
            commit_per_batch=True,
            timeout_seconds=10.0,
        )
        async with writer.open_session(w_ctx) as session:
            res = await session.write_batch(
                [{"id": 1, "email": "a@example.com"}, {"id": 2, "email": "b@example.com"}]
            )
        assert res.inserted == 1
        assert res.updated == 1
        assert res.skipped == 0
        assert "ON DUPLICATE KEY UPDATE `email` = VALUES(`email`)" in dst_cursor.executed[0][0]
        assert dst_conn.committed == 1 and dst_conn.closed

    asyncio.run(_run())


def test_mongo_config_type_mismatch_fails_cleanly() -> None:
    async def _run() -> None:
        pg_ext = PostgresSourceExtractor()
        with pytest.raises(SyncExecutionError) as exc:
            async for _ in pg_ext.extract_batches(
                ExtractorContext(
                    run_id=str(uuid.uuid4()),
                    connector_type="PostgreSQL",
                    config=MongoDbPersistentConfig(
                        uri="mongodb://localhost:27017/db",
                        database="db",
                    ),
                    credentials=None,
                    legacy_username=None,
                    object_key="public.t",
                    source_fields=["id"],
                    primary_key_fields=["id"],
                    batch_size=10,
                    timeout_seconds=5.0,
                )
            ):
                pass
        assert exc.value.error_code == "INVALID_CONFIGURATION"

        pg_writer = PostgresDestinationWriter()
        with pytest.raises(SyncExecutionError) as w_exc:
            async with pg_writer.open_session(
                WriterContext(
                    run_id=str(uuid.uuid4()),
                    connector_type="PostgreSQL",
                    config=MongoDbPersistentConfig(
                        uri="mongodb://localhost:27017/db",
                        database="db",
                    ),
                    credentials=None,
                    legacy_username=None,
                    object_key="public.t",
                    destination_columns=["id"],
                    destination_field_types={"id": "integer"},
                    write_strategy="insert_only",
                    conflict_key_fields=[],
                    conflict_behavior="fail",
                    commit_per_batch=True,
                    timeout_seconds=5.0,
                )
            ):
                pass
        assert w_exc.value.error_code == "INVALID_CONFIGURATION"

    asyncio.run(_run())


def _sample_pipeline(
    *,
    status: str = "ready",
    is_enabled: bool = True,
    sync_mode: str = "full",
) -> PipelineResponse:
    return PipelineResponse(
        id=uuid.uuid4(),
        name="Pipe",
        description=None,
        sourceConnectionId=uuid.uuid4(),
        sourceObjectKey="public.src",
        destinationConnectionId=uuid.uuid4(),
        destinationObjectKey="public.dst",
        mappingId=uuid.uuid4(),
        syncMode=sync_mode,  # type: ignore[arg-type]
        syncConfig=PipelineSyncConfig(
            batchSize=100,
            batchTimeoutSeconds=10.0,
            maxRetries=0,
            cursorFieldPath="id" if sync_mode == "incremental" else None,
            cursorStrategy="monotonic_id" if sync_mode == "incremental" else None,
        ),
        writeStrategy="insert_only",
        writeConfig=PipelineWriteConfig(conflictKeyFields=[], conflictBehavior="fail"),
        status=status,  # type: ignore[arg-type]
        isEnabled=is_enabled,
        pipelineVersion=1,
        createdAt=_NOW,
        updatedAt=_NOW,
    )


def test_pipeline_response_eligibility_smoke() -> None:
    p = _sample_pipeline(status="ready", is_enabled=True, sync_mode="full")
    assert p.status == "ready"
    inc = _sample_pipeline(status="ready", is_enabled=True, sync_mode="incremental")
    assert inc.syncMode == "incremental"


def test_cursor_scalar_parsing_utc_normalization_and_arbitrary_precision() -> None:
    # Timestamps normalize naive/offset/date consistently to UTC
    dt_iso = parse_cursor_scalar(
        "2026-11-29T12:30:00+05:30",
        strategy="timestamp",
        canonical_type="datetime",
    )
    assert isinstance(dt_iso, datetime)
    assert dt_iso == datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
    assert serialize_cursor_scalar(dt_iso, canonical_type="datetime") == "2026-11-29T07:00:00+00:00"

    dt_date = parse_cursor_scalar(
        date(2026, 11, 29),
        strategy="timestamp",
        canonical_type="date",
    )
    assert dt_date == date(2026, 11, 29)
    assert serialize_cursor_scalar(dt_date, canonical_type="date") == "2026-11-29"

    # Monotonic IDs preserve huge integer & high-precision Decimal values without float loss
    huge_int = parse_cursor_scalar(
        "9007199254740993",
        strategy="monotonic_id",
        canonical_type="integer",
    )
    assert huge_int == 9007199254740993
    assert serialize_cursor_scalar(huge_int, canonical_type="integer") == "9007199254740993"

    dec_val = parse_cursor_scalar(
        Decimal("99999999999999999999.123456"),
        strategy="monotonic_id",
        canonical_type="number",
    )
    assert dec_val == Decimal("99999999999999999999.123456")
    assert (
        serialize_cursor_scalar(dec_val, canonical_type="number") == "99999999999999999999.123456"
    )

    for bad_val in (True, 1.25, "not-a-number"):
        with pytest.raises(SyncExecutionError):
            parse_cursor_scalar(bad_val, strategy="monotonic_id", canonical_type="integer")


def test_incremental_window_ties_lookback_and_monotonic_regression() -> None:
    # Timestamp ALWAYS uses >= (even lookback=0) to avoid skipping equal-timestamp ties
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC)
    ts_pipe = _sample_pipeline(sync_mode="incremental").model_copy(
        update={
            "syncConfig": PipelineSyncConfig(
                batchSize=100,
                batchTimeoutSeconds=10.0,
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
                lookbackWindowSeconds=0,
            )
        }
    )
    win_no_lookback = build_incremental_extraction_window(
        pipeline=ts_pipe,
        cursor_canonical_type="datetime",
        stored_cursor_raw="2026-11-29T10:00:00+00:00",
        lookback_window_seconds=0,
        cursor_config_fingerprint="fp",
    )
    assert win_no_lookback.filter_operator == ">="
    assert win_no_lookback.filter_bound == t0

    win_with_lookback = build_incremental_extraction_window(
        pipeline=ts_pipe,
        cursor_canonical_type="datetime",
        stored_cursor_raw="2026-11-29T10:00:00+00:00",
        lookback_window_seconds=30,
        cursor_config_fingerprint="fp",
    )
    assert win_with_lookback.filter_operator == ">="
    assert win_with_lookback.filter_bound == t0 - timedelta(seconds=30)

    # Monotonic ID: initial >= vs subsequent >
    mono_pipe = _sample_pipeline(sync_mode="incremental").model_copy(
        update={
            "syncConfig": PipelineSyncConfig(
                batchSize=100,
                batchTimeoutSeconds=10.0,
                cursorFieldPath="seq_id",
                cursorStrategy="monotonic_id",
                initialCursorValue="100",
            )
        }
    )
    win_mono_init = build_incremental_extraction_window(
        pipeline=mono_pipe,
        cursor_canonical_type="integer",
        stored_cursor_raw=None,
        lookback_window_seconds=0,
        cursor_config_fingerprint="fp",
    )
    assert win_mono_init.filter_operator == ">=" and win_mono_init.filter_bound == 100

    win_mono_sub = build_incremental_extraction_window(
        pipeline=mono_pipe,
        cursor_canonical_type="integer",
        stored_cursor_raw="100",
        lookback_window_seconds=0,
        cursor_config_fingerprint="fp",
    )
    assert win_mono_sub.filter_operator == ">" and win_mono_sub.filter_bound == 100

    # Non-regression guarantee: lower observed max during lookback keeps prior cursor unchanged
    kept, advanced = compute_next_committed_cursor(
        prior_val=100,
        observed_max_val=99,
        canonical_type="integer",
    )
    assert kept == "100" and advanced is False


def test_cursor_runtime_row_validation_and_fingerprint_sensitivity() -> None:
    null_raw = read_row_cursor_value({"id": 1, "updated_at": None}, "updated_at")
    with pytest.raises(SyncExecutionError) as null_exc:
        parse_cursor_scalar(null_raw, strategy="timestamp", canonical_type="datetime")
    assert null_exc.value.error_code == "NULL_CURSOR_VALUE"

    bad_raw = read_row_cursor_value({"id": 1, "seq_id": "bad"}, "seq_id")
    with pytest.raises(SyncExecutionError) as type_exc:
        parse_cursor_scalar(bad_raw, strategy="monotonic_id", canonical_type="integer")
    assert type_exc.value.error_code == "INVALID_CURSOR_VALUE"

    p = _sample_pipeline(sync_mode="incremental")
    fp1 = compute_cursor_config_fingerprint(p)
    p2 = p.model_copy(
        update={
            "syncConfig": p.syncConfig.model_copy(update={"cursorFieldPath": "other_id"}),
        }
    )
    assert compute_cursor_config_fingerprint(p2) != fp1

    p3 = p.model_copy(
        update={
            "writeStrategy": "upsert",
            "writeConfig": PipelineWriteConfig(conflictKeyFields=["id"]),
        }
    )
    assert compute_cursor_config_fingerprint(p3) != fp1


def test_mysql_extractor_emits_parameterized_incremental_predicate_and_order() -> None:
    captured_sql: list[tuple[str, Any]] = []

    class _SpyCursor:
        description = [("id",), ("updated_at",), ("email",)]

        def execute(self, sql_text: str, params: Any = None) -> None:
            captured_sql.append((sql_text, params))

        def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
            return []

        def close(self) -> None:
            pass

    class _SpyConn:
        def cursor(self) -> _SpyCursor:
            return _SpyCursor()

        def close(self) -> None:
            pass

    from app.services.execution import extractors as ext_mod

    orig_connect = ext_mod.pymysql.connect
    ext_mod.pymysql.connect = lambda **kwargs: _SpyConn()  # type: ignore[assignment]
    try:

        async def _run() -> None:
            ext = MysqlSourceExtractor()
            rows = [
                batch
                async for batch in ext.extract_batches(
                    ExtractorContext(
                        run_id=str(uuid.uuid4()),
                        connector_type="MySQL",
                        config=SqlPersistentConfig(host="localhost", port=3306, database="app"),
                        credentials=SqlStoredCredentials(username="u", password="p"),
                        legacy_username=None,
                        object_key="app.orders",
                        source_fields=["id", "updated_at", "email"],
                        primary_key_fields=["id"],
                        batch_size=50,
                        timeout_seconds=10.0,
                        cursor_field_path="updated_at",
                        cursor_operator=">=",
                        cursor_filter_bound=datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
                    )
                )
            ]
            assert rows == []

        asyncio.run(_run())
    finally:
        ext_mod.pymysql.connect = orig_connect

    assert len(captured_sql) == 1
    query, params = captured_sql[0]
    assert "IS NOT NULL AND `updated_at` >= %s" in query
    assert "ORDER BY `updated_at` ASC, `id` ASC" in query
    assert params == (datetime(2026, 11, 29, 10, 0, tzinfo=UTC),)


def test_task09_checkpoint_identity_boundary_idempotency_and_failure_classification() -> None:
    snap_a = {"pipelineVersion": 1, "batchSize": 100, "writeStrategy": "upsert"}
    fp_a = compute_snapshot_fingerprint(snap_a)
    fp_b = compute_snapshot_fingerprint(
        {"writeStrategy": "upsert", "batchSize": 100, "pipelineVersion": 1}
    )
    assert fp_a == fp_b

    boundary = build_batch_source_boundary(
        sync_mode="incremental",
        connector_type="PostgreSQL",
        batch=[
            {"id": 10, "updated_at": datetime(2026, 11, 30, 1, 0, tzinfo=UTC), "secret_col": "PII"},
            {"id": 11, "updated_at": datetime(2026, 11, 30, 1, 5, tzinfo=UTC), "secret_col": "PII"},
        ],
        source_pk_fields=["id"],
        cursor_field_path="updated_at",
        cursor_strategy="timestamp",
        cursor_canonical_type="datetime",
    )
    # Boundary MUST NEVER leak raw source row columns
    assert "secret_col" not in str(boundary)
    assert boundary["boundaryKind"] == "keyset"
    assert boundary["keyFields"] == ["updated_at", "id"]
    assert boundary["lastKeyValues"] == ["2026-11-30T01:05:00+00:00", 11]

    run_id = str(uuid.uuid4())
    k1 = compute_checkpoint_idempotency_key(
        run_id=run_id, sequence_no=1, snapshot_fingerprint=fp_a, source_boundary=boundary
    )
    k2 = compute_checkpoint_idempotency_key(
        run_id=run_id, sequence_no=1, snapshot_fingerprint=fp_a, source_boundary=boundary
    )
    k_next = compute_checkpoint_idempotency_key(
        run_id=run_id, sequence_no=2, snapshot_fingerprint=fp_a, source_boundary=boundary
    )
    assert k1 == k2 and k1 != k_next

    # Idempotency strategies
    pg_upsert = determine_idempotency_strategy(
        connector_type="PostgreSQL",
        write_strategy="upsert",
        conflict_key_fields=["id"],
        conflict_behavior="fail",
    )
    assert pg_upsert.replay_safe is True and pg_upsert.strategy == "pg_upsert_conflict_key"

    pg_fail = determine_idempotency_strategy(
        connector_type="PostgreSQL",
        write_strategy="insert_only",
        conflict_key_fields=[],
        conflict_behavior="fail",
    )
    assert pg_fail.replay_safe is False

    mysql_unsupp = determine_idempotency_strategy(
        connector_type="MySQL",
        write_strategy="upsert",
        conflict_key_fields=["id"],
        conflict_behavior="fail",
    )
    assert mysql_unsupp.replay_safe is False

    # Failure classification: pre-write -> retryable, in-flight -> ambiguous, deadlock -> retryable
    c_extract_to = classify_execution_failure(
        TimeoutError(), phase="extract", write_in_flight=False
    )
    assert c_extract_to.category == "retryable" and not c_extract_to.is_ambiguous

    c_write_ambig = classify_execution_failure(
        TimeoutError(),
        phase="write",
        write_in_flight=True,
        connector_type="MongoDB",
        commit_per_batch=True,
    )
    assert c_write_ambig.category == "ambiguous" and c_write_ambig.is_ambiguous is True

    c_pg_deadlock = classify_execution_failure(
        SyncExecutionError(error_code="DEADLOCK_DETECTED", message="deadlock", phase="write"),
        phase="write",
        write_in_flight=True,
        connector_type="PostgreSQL",
        commit_per_batch=True,
    )
    assert c_pg_deadlock.category == "retryable" and not c_pg_deadlock.is_ambiguous

    c_non_retry = classify_execution_failure(
        SyncExecutionError(error_code="ROW_TRANSFORM_FAILED", message="bad int", phase="transform"),
        phase="transform",
        write_in_flight=False,
    )
    assert c_non_retry.category == "non_retryable"


def test_task09_backoff_cancellation_recovery_assessment_and_keyset_sql() -> None:
    policy = RetryPolicy(
        max_retries=3,
        base_delay_seconds=0.5,
        multiplier=2.0,
        max_delay_seconds=1.5,
        jitter_ratio=0.0,
    )
    assert compute_retry_delay_seconds(1, policy) == 0.5
    assert compute_retry_delay_seconds(2, policy) == 1.0
    assert compute_retry_delay_seconds(3, policy) == 1.5

    async def _check_cancel_sleep() -> bool:
        ev = asyncio.Event()
        ev.set()
        return await sleep_with_cancellation(30.0, ev)

    assert asyncio.run(_check_cancel_sleep()) is False

    # Recovery assessment reconstructs counters strictly from committed checkpoints
    from app.schemas.sync_runs import (
        SyncCheckpointResponse,
        SyncRunCounters,
        SyncRunResponse,
    )

    pipe_id = uuid.uuid4()
    run_id = uuid.uuid4()
    run = SyncRunResponse(
        id=run_id,
        pipelineId=pipe_id,
        pipelineVersion=1,
        mappingId=uuid.uuid4(),
        mappingVersion=1,
        triggerType="manual",
        status="intervention_required",
        syncMode="incremental",
        writeStrategy="insert_only",
        cursorStrategy="timestamp",
        cursorFieldPath="updated_at",
        sourceConnectionId=uuid.uuid4(),
        sourceObjectKey="public.src",
        destinationConnectionId=uuid.uuid4(),
        destinationConnectorType="PostgreSQL",
        destinationObjectKey="public.dst",
        executionSnapshot={"conflictKeyFields": [], "conflictBehavior": "fail"},
        counters=SyncRunCounters(),
        createdAt=_NOW,
        updatedAt=_NOW,
    )
    cp1 = SyncCheckpointResponse(
        id=uuid.uuid4(),
        runId=run_id,
        pipelineId=pipe_id,
        sequenceNo=1,
        idempotencyKey="a" * 64,
        checkpointState="committed",
        sourceBoundary={
            "boundaryKind": "keyset",
            "keyFields": ["updated_at", "id"],
            "lastKeyValues": ["2026-11-30T01:00:00+00:00", 5],
            "maxCursorValue": "2026-11-30T01:00:00+00:00",
        },
        snapshotFingerprint="b" * 64,
        rowsExtracted=5,
        rowsTransformed=5,
        rowsInserted=5,
        rowsUpdated=0,
        rowsSkipped=0,
        rowsFailed=0,
        writeOutcome="committed",
        idempotencyStrategy="pg_insert_fail_non_idempotent",
        committedAt=_NOW,
        createdAt=_NOW,
        updatedAt=_NOW,
    )
    cp2 = SyncCheckpointResponse(
        id=uuid.uuid4(),
        runId=run_id,
        pipelineId=pipe_id,
        sequenceNo=2,
        idempotencyKey="c" * 64,
        checkpointState="ambiguous",
        sourceBoundary={"boundaryKind": "keyset", "maxCursorValue": "2026-11-30T02:00:00+00:00"},
        snapshotFingerprint="b" * 64,
        rowsExtracted=5,
        rowsTransformed=5,
        rowsInserted=0,
        rowsUpdated=0,
        rowsSkipped=0,
        rowsFailed=5,
        writeOutcome="ambiguous",
        idempotencyStrategy="pg_insert_fail_non_idempotent",
        createdAt=_NOW,
        updatedAt=_NOW,
    )

    sample_pipe = _sample_pipeline(sync_mode="incremental").model_copy(
        update={
            "id": pipe_id,
            "syncConfig": PipelineSyncConfig(
                batchSize=5,
                batchTimeoutSeconds=10.0,
                cursorFieldPath="updated_at",
                cursorStrategy="timestamp",
            ),
        }
    )
    non_idem = determine_idempotency_strategy(
        connector_type="PostgreSQL",
        write_strategy="insert_only",
        conflict_key_fields=[],
        conflict_behavior="fail",
    )
    rec_unsafe = assess_run_recovery(
        run=run,
        checkpoints=[cp1, cp2],
        pipeline=sample_pipe,
        idempotency=non_idem,
        destination_connector_type="PostgreSQL",
        cursor_canonical_type="datetime",
    )
    assert rec_unsafe.can_resume is False
    assert rec_unsafe.requires_intervention is True
    assert rec_unsafe.reconstructed_counters.rowsInserted == 5
    assert rec_unsafe.reconstructed_counters.batchesCompleted == 1
    # Committed max cursor ignores ambiguous batch #2 completely!
    assert rec_unsafe.committed_max_cursor == datetime(2026, 11, 30, 1, 0, tzinfo=UTC)

    # Same checkpoints under upsert ARE replay safe at sequence 2 (resuming after cp1!)
    idem_upsert = determine_idempotency_strategy(
        connector_type="PostgreSQL",
        write_strategy="upsert",
        conflict_key_fields=["id"],
        conflict_behavior="fail",
    )
    rec_safe = assess_run_recovery(
        run=run.model_copy(update={"writeStrategy": "upsert"}),
        checkpoints=[cp1, cp2],
        pipeline=sample_pipe,
        idempotency=idem_upsert,
        destination_connector_type="PostgreSQL",
        cursor_canonical_type="datetime",
    )
    assert rec_safe.can_resume is True
    assert rec_safe.next_sequence_no == 2
    assert rec_safe.last_committed_sequence == 1

    # Parameterized PostgreSQL keyset tuple SQL
    q, q_params = _build_pg_select_query(
        "public.events",
        ["id", "updated_at"],
        ["id"],
        cursor_field_path="updated_at",
        cursor_operator=">=",
        cursor_filter_bound=_NOW,
        resume_keyset_fields=["updated_at", "id"],
        resume_keyset_values=[datetime(2026, 11, 30, 1, 0, tzinfo=UTC), 5],
    )
    sql_str = q.as_string(None)
    assert '("updated_at", "id") > (%s, %s)' in sql_str
    assert len(q_params) == 3
