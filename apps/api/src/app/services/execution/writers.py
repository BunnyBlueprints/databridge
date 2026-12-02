"""Connector-specific batched destination writers for runtime pipeline execution."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit

import psycopg
import psycopg.errors
import pymysql
import pymysql.err
from bson.decimal128 import Decimal128
from psycopg import sql
from psycopg.types.json import Jsonb

from app.schemas.connection_test import ConnectorType
from app.schemas.connections import MongoDbPersistentConfig, SqlPersistentConfig
from app.schemas.pipelines import InsertConflictBehavior, PipelineWriteStrategy
from app.schemas.schemas import CanonicalFieldType, SchemaFieldResponse
from app.services.credential_encryption import (
    MongoDbStoredCredentials,
    SqlStoredCredentials,
    StoredCredentialPayload,
)
from app.services.discovery.mongodb_discoverer import _classify_mongo_error
from app.services.execution.errors import SyncExecutionError
from app.services.execution.identifiers import (
    parse_and_quote_sql_object,
    quote_sql_identifier,
    validate_mongo_collection_name,
    validate_mongo_field_path,
)
from app.services.testers.mysql_tester import _classify_mysql_error
from app.services.testers.postgres_tester import _classify_postgres_error

logger = logging.getLogger("databridge.api")

PostgresConnectFn = Callable[..., Any]
MysqlConnectFn = Callable[..., Any]
MongoClientFactory = Callable[..., Any]


@dataclass(frozen=True)
class WriterContext:
    """Typed, memory-scoped runtime context for batched destination writes."""

    run_id: str
    connector_type: ConnectorType
    config: SqlPersistentConfig | MongoDbPersistentConfig
    credentials: StoredCredentialPayload | None
    legacy_username: str | None
    object_key: str
    destination_columns: list[str]
    destination_field_types: dict[str, CanonicalFieldType]
    write_strategy: PipelineWriteStrategy
    conflict_key_fields: list[str]
    conflict_behavior: InsertConflictBehavior
    commit_per_batch: bool
    timeout_seconds: float


@dataclass(frozen=True)
class WriteBatchResult:
    """Exact row counts committed by writing a single transformed batch."""

    inserted: int
    updated: int
    skipped: int


class DestinationWriteSession(Protocol):
    """Open destination write session supporting batched writes inside a run."""

    async def write_batch(self, rows: list[dict[str, Any]]) -> WriteBatchResult:
        """Write one transformed batch and return exact inserted/updated/skipped counts."""
        ...


class DestinationWriter(Protocol):
    """Connector destination writer interface."""

    connector_type: ConnectorType

    def open_session(self, ctx: WriterContext) -> AsyncIterator[DestinationWriteSession]:
        """Open a scoped destination connection/session for writing batches."""
        ...


def _adapt_pg_value(value: Any, canonical_type: CanonicalFieldType | None) -> Any:
    if value is None:
        return None
    if canonical_type in ("json", "object", "array") and isinstance(value, (dict, list)):
        return Jsonb(value)
    return value


def _build_pg_insert_statement(
    *,
    object_key: str,
    columns: list[str],
    row_count: int,
    write_strategy: PipelineWriteStrategy,
    conflict_key_fields: list[str],
    conflict_behavior: InsertConflictBehavior,
) -> tuple[sql.Composed, bool]:
    parts = [
        quote_sql_identifier(p, dialect="postgresql").strip('"') for p in object_key.split(".")
    ]
    table_ident = sql.Identifier(*parts)
    col_idents = [quote_sql_identifier(c, dialect="postgresql").strip('"') for c in columns]
    col_list_sql = sql.SQL(", ").join(sql.Identifier(c) for c in col_idents)
    row_placeholder = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() * len(columns)))
    values_sql = sql.SQL(", ").join([row_placeholder] * row_count)

    base = sql.SQL("INSERT INTO {table} ({cols}) VALUES {vals}").format(
        table=table_ident,
        cols=col_list_sql,
        vals=values_sql,
    )

    if write_strategy == "insert_only":
        if conflict_behavior == "skip":
            return (
                sql.SQL("{base} ON CONFLICT DO NOTHING RETURNING 1").format(base=base),
                False,
            )
        return sql.SQL("{base} RETURNING 1").format(base=base), False

    conflict_idents = sql.SQL(", ").join(
        sql.Identifier(quote_sql_identifier(k, dialect="postgresql").strip('"'))
        for k in conflict_key_fields
    )
    conflict_key_set = set(conflict_key_fields)
    non_key_cols = [c for c in col_idents if c not in conflict_key_set]
    if not non_key_cols:
        return (
            sql.SQL("{base} ON CONFLICT ({keys}) DO NOTHING RETURNING 1").format(
                base=base,
                keys=conflict_idents,
            ),
            False,
        )

    assignments = sql.SQL(", ").join(
        sql.SQL("{col} = EXCLUDED.{col}").format(col=sql.Identifier(col)) for col in non_key_cols
    )
    return (
        sql.SQL("{base} ON CONFLICT ({keys}) DO UPDATE SET {sets} RETURNING (xmax = 0)").format(
            base=base,
            keys=conflict_idents,
            sets=assignments,
        ),
        True,
    )


def _classify_pg_write_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, psycopg.errors.DeadlockDetected):
        return (
            "DEADLOCK_DETECTED",
            "PostgreSQL detected a write deadlock and rolled back the transaction cleanly.",
        )
    if isinstance(exc, psycopg.errors.SerializationFailure):
        return (
            "SERIALIZATION_FAILURE",
            "PostgreSQL encountered a serialization conflict and rolled back cleanly.",
        )
    if isinstance(
        exc,
        (
            psycopg.errors.UniqueViolation,
            psycopg.errors.CardinalityViolation,
            psycopg.errors.ForeignKeyViolation,
            psycopg.errors.CheckViolation,
            psycopg.errors.NotNullViolation,
        ),
    ):
        if isinstance(exc, psycopg.errors.CardinalityViolation):
            return (
                "DESTINATION_CONFLICT",
                "Source batch contains duplicate rows for the configured upsert conflict key.",
            )
        return (
            "DESTINATION_CONFLICT",
            "Destination constraint or conflict violation rejected the write batch.",
        )
    err_code, safe_msg, _ = _classify_postgres_error(exc)
    return err_code, safe_msg


class _PostgresWriteSession:
    def __init__(self, conn: Any, ctx: WriterContext) -> None:
        self._conn = conn
        self._ctx = ctx

    async def write_batch(self, rows: list[dict[str, Any]]) -> WriteBatchResult:
        if not rows:
            return WriteBatchResult(inserted=0, updated=0, skipped=0)

        cols = self._ctx.destination_columns
        stmt, returns_xmax = _build_pg_insert_statement(
            object_key=self._ctx.object_key,
            columns=cols,
            row_count=len(rows),
            write_strategy=self._ctx.write_strategy,
            conflict_key_fields=self._ctx.conflict_key_fields,
            conflict_behavior=self._ctx.conflict_behavior,
        )
        params: list[Any] = []
        for row in rows:
            for col in cols:
                params.append(
                    _adapt_pg_value(row.get(col), self._ctx.destination_field_types.get(col))
                )

        async def _execute_insert() -> list[tuple[Any, ...]]:
            async with self._conn.cursor() as cur:
                await cur.execute(stmt, tuple(params))
                return list(await cur.fetchall())

        try:
            async with asyncio.timeout(self._ctx.timeout_seconds):
                if self._ctx.commit_per_batch:
                    async with self._conn.transaction():
                        returned = await _execute_insert()
                else:
                    returned = await _execute_insert()
        except Exception as exc:
            error_code, safe_msg = _classify_pg_write_error(exc)
            raise SyncExecutionError(
                error_code=error_code,
                message=safe_msg,
                phase="write",
            ) from exc

        if returns_xmax:
            inserted = sum(1 for r in returned if bool(r[0]))
            updated = len(returned) - inserted
            return WriteBatchResult(inserted=inserted, updated=updated, skipped=0)

        inserted = len(returned)
        skipped = max(0, len(rows) - inserted)
        return WriteBatchResult(inserted=inserted, updated=0, skipped=skipped)


class PostgresDestinationWriter:
    """Writes transformed row batches to PostgreSQL with parameterized SQL and batch tx."""

    connector_type: ConnectorType = "PostgreSQL"

    def __init__(self, connect_fn: PostgresConnectFn | None = None) -> None:
        self._connect_fn: PostgresConnectFn = connect_fn or psycopg.AsyncConnection.connect

    @asynccontextmanager
    async def open_session(self, ctx: WriterContext) -> AsyncIterator[DestinationWriteSession]:
        if not isinstance(ctx.config, SqlPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to PostgreSQL destination writer.",
                phase="write",
            )
        username = (
            ctx.credentials.username.get_secret_value()
            if isinstance(ctx.credentials, SqlStoredCredentials)
            and ctx.credentials.username is not None
            else ctx.legacy_username
        )
        if not username:
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="PostgreSQL destination username credential is required for writing.",
                phase="write",
            )

        parse_and_quote_sql_object(ctx.object_key, dialect="postgresql")
        for col in ctx.destination_columns:
            quote_sql_identifier(col, dialect="postgresql")
        for key in ctx.conflict_key_fields:
            quote_sql_identifier(key, dialect="postgresql")

        connect_timeout = max(1, math.ceil(ctx.timeout_seconds))
        statement_timeout_ms = max(250, int(ctx.timeout_seconds * 1000))
        connect_kwargs: dict[str, Any] = {
            "host": ctx.config.host,
            "port": ctx.config.port,
            "dbname": ctx.config.database,
            "user": username,
            "connect_timeout": connect_timeout,
            "options": f"-c statement_timeout={statement_timeout_ms}",
            "autocommit": False,
        }
        if isinstance(ctx.credentials, SqlStoredCredentials) and ctx.credentials.password:
            connect_kwargs["password"] = ctx.credentials.password.get_secret_value()

        conn: Any = None
        try:
            async with asyncio.timeout(ctx.timeout_seconds):
                conn = await self._connect_fn(**connect_kwargs)
        except SyncExecutionError:
            raise
        except Exception as exc:
            error_code, safe_msg = _classify_pg_write_error(exc)
            raise SyncExecutionError(
                error_code=error_code,
                message=safe_msg,
                phase="write",
            ) from exc

        try:
            if not ctx.commit_per_batch:
                body_failed = False
                try:
                    async with conn.transaction():
                        try:
                            yield _PostgresWriteSession(conn, ctx)
                        except BaseException:
                            body_failed = True
                            raise
                except SyncExecutionError:
                    raise
                except Exception as exc:
                    if body_failed:
                        raise
                    error_code, safe_msg = _classify_pg_write_error(exc)
                    raise SyncExecutionError(
                        error_code=error_code,
                        message=safe_msg,
                        phase="write",
                    ) from exc
            else:
                yield _PostgresWriteSession(conn, ctx)
        finally:
            if conn is not None:
                try:
                    await conn.close()
                except Exception as close_exc:
                    logger.debug(
                        "PostgreSQL writer connection cleanup failed: %s",
                        type(close_exc).__name__,
                    )


def _adapt_mongo_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return Decimal128(value)
    return value


def _set_nested_value(doc: dict[str, Any], field_path: str, value: Any) -> None:
    segments = validate_mongo_field_path(field_path)
    target = doc
    for seg in segments[:-1]:
        existing = target.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            target[seg] = existing
        target = existing
    target[segments[-1]] = _adapt_mongo_value(value)


def _get_nested_value(doc: dict[str, Any], field_path: str) -> Any:
    cursor: Any = doc
    for seg in field_path.split("."):
        if not isinstance(cursor, dict) or seg not in cursor:
            return None
        cursor = cursor[seg]
    return cursor


class _MongoWriteSession:
    def __init__(self, collection: Any, ctx: WriterContext) -> None:
        self._collection = collection
        self._ctx = ctx

    async def write_batch(self, rows: list[dict[str, Any]]) -> WriteBatchResult:
        if not rows:
            return WriteBatchResult(inserted=0, updated=0, skipped=0)

        import pymongo
        import pymongo.errors

        docs: list[dict[str, Any]] = []
        for row in rows:
            doc: dict[str, Any] = {}
            for col in self._ctx.destination_columns:
                _set_nested_value(doc, col, row.get(col))
            docs.append(doc)

        if self._ctx.write_strategy == "insert_only":
            ordered = self._ctx.conflict_behavior == "fail"
            try:
                async with asyncio.timeout(self._ctx.timeout_seconds):
                    res = await self._collection.insert_many(docs, ordered=ordered)
                return WriteBatchResult(inserted=len(res.inserted_ids), updated=0, skipped=0)
            except pymongo.errors.BulkWriteError as bwe:
                details = bwe.details or {}
                write_errors = details.get("writeErrors", [])
                all_dup_keys = bool(write_errors) and all(
                    isinstance(err, dict) and err.get("code") == 11000 for err in write_errors
                )
                if self._ctx.conflict_behavior == "skip" and all_dup_keys:
                    n_inserted = int(details.get("nInserted", 0))
                    return WriteBatchResult(
                        inserted=n_inserted,
                        updated=0,
                        skipped=max(0, len(docs) - n_inserted),
                    )
                raise SyncExecutionError(
                    error_code="DESTINATION_CONFLICT"
                    if all_dup_keys
                    else "DESTINATION_WRITE_FAILED",
                    message=(
                        "MongoDB insert rejected due to duplicate key conflict."
                        if all_dup_keys
                        else "MongoDB batch write failed."
                    ),
                    phase="write",
                ) from bwe
            except Exception as exc:
                err_code, safe_msg, _ = _classify_mongo_error(exc)
                raise SyncExecutionError(
                    error_code=err_code,
                    message=safe_msg,
                    phase="write",
                ) from exc

        # Upsert via UpdateOne bulk_write
        ops: list[pymongo.UpdateOne] = []
        for doc in docs:
            filter_doc: dict[str, Any] = {}
            for key_path in self._ctx.conflict_key_fields:
                key_val = _get_nested_value(doc, key_path)
                if key_val is None:
                    raise SyncExecutionError(
                        error_code="DESTINATION_CONFLICT",
                        message=(
                            f"Upsert conflict key '{key_path}' cannot be NULL for MongoDB upsert."
                        ),
                        phase="write",
                    )
                filter_doc[key_path] = key_val
            set_doc = {k: v for k, v in doc.items() if k != "_id"}
            ops.append(
                pymongo.UpdateOne(
                    filter_doc,
                    {"$set": set_doc} if set_doc else {"$setOnInsert": filter_doc},
                    upsert=True,
                )
            )

        try:
            async with asyncio.timeout(self._ctx.timeout_seconds):
                bulk_res = await self._collection.bulk_write(ops, ordered=True)
            return WriteBatchResult(
                inserted=int(bulk_res.upserted_count),
                updated=int(bulk_res.matched_count),
                skipped=0,
            )
        except Exception as exc:
            err_code, safe_msg, _ = _classify_mongo_error(exc)
            raise SyncExecutionError(
                error_code=err_code,
                message=safe_msg,
                phase="write",
            ) from exc


class MongoDestinationWriter:
    """Non-transactional batched MongoDB collection writer."""

    connector_type: ConnectorType = "MongoDB"

    def __init__(self, client_factory: MongoClientFactory | None = None) -> None:
        if client_factory is None:
            import pymongo

            self._client_factory: MongoClientFactory = pymongo.AsyncMongoClient
        else:
            self._client_factory = client_factory

    @asynccontextmanager
    async def open_session(self, ctx: WriterContext) -> AsyncIterator[DestinationWriteSession]:
        if not isinstance(ctx.config, MongoDbPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to MongoDB destination writer.",
                phase="write",
            )
        coll_name = validate_mongo_collection_name(ctx.object_key)
        for col in ctx.destination_columns:
            validate_mongo_field_path(col)
        for key in ctx.conflict_key_fields:
            validate_mongo_field_path(key)

        creds = ctx.credentials if isinstance(ctx.credentials, MongoDbStoredCredentials) else None
        target_uri = (
            creds.connectionUri.get_secret_value().strip()
            if creds and creds.connectionUri is not None
            else ctx.config.uri
        )
        timeout_ms = max(250, int(ctx.timeout_seconds * 1000))
        parsed = urlsplit(target_uri)
        has_userinfo = parsed.username is not None or "@" in parsed.netloc
        kwargs: dict[str, Any] = {
            "host": target_uri,
            "connectTimeoutMS": timeout_ms,
            "serverSelectionTimeoutMS": timeout_ms,
            "socketTimeoutMS": timeout_ms,
        }
        pw = creds.password.get_secret_value() if creds and creds.password is not None else None
        user = (
            creds.username.get_secret_value()
            if creds and creds.username is not None
            else ctx.legacy_username
        )
        if has_userinfo:
            if parsed.password is None and pw is not None:
                kwargs["password"] = pw
        else:
            if user:
                kwargs["username"] = user
            if pw is not None:
                kwargs["password"] = pw

        client: Any = None
        try:
            client = self._client_factory(**kwargs)
            yield _MongoWriteSession(client[ctx.config.database][coll_name], ctx)
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logger.debug(
                        "MongoDB writer client cleanup failed: %s",
                        type(close_exc).__name__,
                    )


def _build_mysql_insert_sql(
    *,
    object_key: str,
    columns: list[str],
    row_count: int,
    write_strategy: PipelineWriteStrategy,
    conflict_key_fields: list[str],
    conflict_behavior: InsertConflictBehavior,
) -> str:
    table_q = parse_and_quote_sql_object(object_key, dialect="mysql")
    col_q = ", ".join(quote_sql_identifier(c, dialect="mysql") for c in columns)
    row_ph = f"({', '.join(['%s'] * len(columns))})"
    values_sql = ", ".join([row_ph] * row_count)

    if write_strategy == "insert_only":
        prefix = "INSERT IGNORE INTO" if conflict_behavior == "skip" else "INSERT INTO"
        return f"{prefix} {table_q} ({col_q}) VALUES {values_sql}"  # noqa: S608

    key_set = set(conflict_key_fields)
    non_key_cols = [c for c in columns if c not in key_set]
    if not non_key_cols:
        return f"INSERT IGNORE INTO {table_q} ({col_q}) VALUES {values_sql}"  # noqa: S608
    assignments = ", ".join(
        f"{quote_sql_identifier(c, dialect='mysql')} = "
        f"VALUES({quote_sql_identifier(c, dialect='mysql')})"
        for c in non_key_cols
    )
    return (
        f"INSERT INTO {table_q} ({col_q}) VALUES {values_sql} "  # noqa: S608
        f"ON DUPLICATE KEY UPDATE {assignments}"
    )


class _MysqlWriteSession:
    def __init__(self, conn: Any, ctx: WriterContext) -> None:
        self._conn = conn
        self._ctx = ctx

    async def write_batch(self, rows: list[dict[str, Any]]) -> WriteBatchResult:
        if not rows:
            return WriteBatchResult(inserted=0, updated=0, skipped=0)

        cols = self._ctx.destination_columns
        stmt = _build_mysql_insert_sql(
            object_key=self._ctx.object_key,
            columns=cols,
            row_count=len(rows),
            write_strategy=self._ctx.write_strategy,
            conflict_key_fields=self._ctx.conflict_key_fields,
            conflict_behavior=self._ctx.conflict_behavior,
        )
        params: list[Any] = []
        for row in rows:
            for col in cols:
                val = row.get(col)
                if self._ctx.destination_field_types.get(col) in (
                    "json",
                    "object",
                    "array",
                ) and isinstance(val, (dict, list)):
                    import json

                    val = json.dumps(val, separators=(",", ":"), sort_keys=True)
                params.append(val)

        def _exec_sync() -> int:
            cur = self._conn.cursor()
            try:
                cur.execute(stmt, tuple(params))
                affected = int(cur.rowcount or 0)
                if self._ctx.commit_per_batch:
                    self._conn.commit()
                return affected
            except Exception:
                if self._ctx.commit_per_batch:
                    self._conn.rollback()
                raise
            finally:
                cur.close()

        try:
            affected = await asyncio.to_thread(_exec_sync)
        except pymysql.err.IntegrityError as exc:
            raise SyncExecutionError(
                error_code="DESTINATION_CONFLICT",
                message="MySQL destination constraint or duplicate conflict rejected batch.",
                phase="write",
            ) from exc
        except Exception as exc:
            err_code, safe_msg, _ = _classify_mysql_error(exc)
            raise SyncExecutionError(error_code=err_code, message=safe_msg, phase="write") from exc

        if self._ctx.write_strategy == "insert_only":
            inserted = (
                min(len(rows), affected) if self._ctx.conflict_behavior == "skip" else len(rows)
            )
            return WriteBatchResult(
                inserted=inserted,
                updated=0,
                skipped=max(0, len(rows) - inserted),
            )
        # MySQL ON DUPLICATE KEY UPDATE reports 1 per inserted row and 2 per updated row.
        updated = max(0, affected - len(rows))
        inserted = max(0, len(rows) - updated)
        return WriteBatchResult(inserted=inserted, updated=updated, skipped=0)


class MysqlDestinationWriter:
    """Batched PyMySQL destination writer (unit-tested only; live MySQL unverified)."""

    connector_type: ConnectorType = "MySQL"

    def __init__(self, connect_fn: MysqlConnectFn | None = None) -> None:
        self._connect_fn: MysqlConnectFn = connect_fn or pymysql.connect

    @asynccontextmanager
    async def open_session(self, ctx: WriterContext) -> AsyncIterator[DestinationWriteSession]:
        if not isinstance(ctx.config, SqlPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to MySQL destination writer.",
                phase="write",
            )
        username = (
            ctx.credentials.username.get_secret_value()
            if isinstance(ctx.credentials, SqlStoredCredentials)
            and ctx.credentials.username is not None
            else ctx.legacy_username
        )
        if not username:
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="MySQL destination username credential is required for writing.",
                phase="write",
            )
        timeout_sec = max(1, math.ceil(ctx.timeout_seconds))
        connect_kwargs: dict[str, Any] = {
            "host": ctx.config.host,
            "port": ctx.config.port,
            "database": ctx.config.database,
            "user": username,
            "connect_timeout": timeout_sec,
            "write_timeout": timeout_sec,
            "autocommit": False,
        }
        if isinstance(ctx.credentials, SqlStoredCredentials) and ctx.credentials.password:
            connect_kwargs["password"] = ctx.credentials.password.get_secret_value()

        conn: Any = None
        try:
            conn = await asyncio.to_thread(self._connect_fn, **connect_kwargs)
            yield _MysqlWriteSession(conn, ctx)
            if not ctx.commit_per_batch:
                await asyncio.to_thread(conn.commit)
        except Exception:
            if conn is not None and not ctx.commit_per_batch:
                try:
                    await asyncio.to_thread(conn.rollback)
                except Exception as rb_exc:
                    logger.debug("MySQL rollback failed: %s", type(rb_exc).__name__)
            raise
        finally:
            if conn is not None:
                try:
                    await asyncio.to_thread(conn.close)
                except Exception as close_exc:
                    logger.debug(
                        "MySQL writer connection cleanup failed: %s",
                        type(close_exc).__name__,
                    )


class DestinationWriterRegistry:
    """Registry resolving connector-specific destination writers."""

    def __init__(self, writers: dict[ConnectorType, DestinationWriter]) -> None:
        self._writers = dict(writers)

    def get(self, connector_type: ConnectorType) -> DestinationWriter | None:
        return self._writers.get(connector_type)


def create_default_destination_writer_registry() -> DestinationWriterRegistry:
    """Create the default destination writer registry."""
    return DestinationWriterRegistry(
        {
            "PostgreSQL": PostgresDestinationWriter(),
            "MongoDB": MongoDestinationWriter(),
            "MySQL": MysqlDestinationWriter(),
        }
    )


def build_destination_field_type_map(
    fields: list[SchemaFieldResponse],
) -> dict[str, CanonicalFieldType]:
    """Build field path -> canonical type map for destination value adaptation."""
    return {field.fieldPath: field.canonicalType for field in fields}
