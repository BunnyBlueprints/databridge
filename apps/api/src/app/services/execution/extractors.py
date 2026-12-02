"""Connector-specific bounded source extractors for runtime pipeline execution."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import psycopg
import pymysql
import pymysql.cursors
from bson import ObjectId
from bson.decimal128 import Decimal128
from psycopg import sql

from app.schemas.connection_test import ConnectorType
from app.schemas.connections import MongoDbPersistentConfig, SqlPersistentConfig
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
class ExtractorContext:
    """Typed, memory-scoped runtime context for bounded source extraction."""

    run_id: str
    connector_type: ConnectorType
    config: SqlPersistentConfig | MongoDbPersistentConfig
    credentials: StoredCredentialPayload | None
    legacy_username: str | None
    object_key: str
    source_fields: list[str]
    primary_key_fields: list[str]
    batch_size: int
    timeout_seconds: float
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cursor_field_path: str | None = None
    cursor_operator: Literal[">=", ">"] | None = None
    cursor_filter_bound: datetime | date | int | Decimal | None = None
    resume_keyset_fields: list[str] | None = None
    resume_keyset_values: list[Any] | None = None


class SourceExtractor(Protocol):
    """Streaming batch source extractor interface."""

    connector_type: ConnectorType

    def extract_batches(self, ctx: ExtractorContext) -> AsyncIterator[list[dict[str, Any]]]:
        """Yield bounded record batches from the resolved source object."""
        ...


def _normalize_mongo_value(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, dict):
        return {k: _normalize_mongo_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_mongo_value(item) for item in value]
    return value


def _to_mongo_cursor_param(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, Decimal):
        return Decimal128(str(value))
    return value


def _build_pg_select_query(
    object_key: str,
    columns: list[str],
    pk_fields: list[str],
    *,
    cursor_field_path: str | None = None,
    cursor_operator: Literal[">=", ">"] | None = None,
    cursor_filter_bound: Any = None,
    resume_keyset_fields: list[str] | None = None,
    resume_keyset_values: list[Any] | None = None,
) -> tuple[sql.Composed, tuple[Any, ...]]:
    parts = [
        quote_sql_identifier(p, dialect="postgresql").strip('"') for p in object_key.split(".")
    ]
    table_ident = sql.Identifier(*parts)
    col_idents = sql.SQL(", ").join(
        sql.Identifier(quote_sql_identifier(col, dialect="postgresql").strip('"'))
        for col in columns
    )
    query = sql.SQL("SELECT {cols} FROM {table}").format(cols=col_idents, table=table_ident)

    params: list[Any] = []
    where_clauses: list[sql.Composed] = []
    if cursor_field_path is not None:
        cursor_ident = sql.Identifier(
            quote_sql_identifier(cursor_field_path, dialect="postgresql").strip('"')
        )
        where_clauses.append(sql.SQL("{col} IS NOT NULL").format(col=cursor_ident))
        if cursor_filter_bound is not None:
            if cursor_operator not in (">=", ">"):
                raise SyncExecutionError(
                    error_code="INVALID_CURSOR_VALUE",
                    message="Unsupported incremental cursor comparison operator.",
                    phase="extract",
                )
            op_sql = sql.SQL(">=") if cursor_operator == ">=" else sql.SQL(">")
            where_clauses.append(
                sql.SQL("{col} {op} {val}").format(
                    col=cursor_ident,
                    op=op_sql,
                    val=sql.Placeholder(),
                )
            )
            params.append(cursor_filter_bound)

    if resume_keyset_fields and resume_keyset_values:
        if len(resume_keyset_fields) != len(resume_keyset_values):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Checkpoint resume keyset fields and values length mismatch.",
                phase="extract",
            )
        rk_idents = [
            sql.Identifier(quote_sql_identifier(f, dialect="postgresql").strip('"'))
            for f in resume_keyset_fields
        ]
        if len(rk_idents) == 1:
            where_clauses.append(
                sql.SQL("{col} > {val}").format(col=rk_idents[0], val=sql.Placeholder())
            )
        else:
            where_clauses.append(
                sql.SQL("({cols}) > ({vals})").format(
                    cols=sql.SQL(", ").join(rk_idents),
                    vals=sql.SQL(", ").join(sql.Placeholder() * len(rk_idents)),
                )
            )
        params.extend(resume_keyset_values)

    if where_clauses:
        query = sql.SQL("{base} WHERE {where}").format(
            base=query,
            where=sql.SQL(" AND ").join(where_clauses),
        )

    order_cols: list[str] = []
    if resume_keyset_fields:
        order_cols.extend(resume_keyset_fields)
    if cursor_field_path is not None and cursor_field_path not in order_cols:
        order_cols.append(cursor_field_path)
    for pk in pk_fields:
        if pk not in order_cols:
            order_cols.append(pk)

    if order_cols:
        order_idents = sql.SQL(", ").join(
            sql.SQL("{} ASC").format(
                sql.Identifier(quote_sql_identifier(col, dialect="postgresql").strip('"'))
            )
            for col in order_cols
        )
        query = sql.SQL("{base} ORDER BY {order}").format(base=query, order=order_idents)

    return query, tuple(params)


class PostgresSourceExtractor:
    """Streams PostgreSQL rows inside a READ ONLY transaction via named server cursor."""

    connector_type: ConnectorType = "PostgreSQL"

    def __init__(self, connect_fn: PostgresConnectFn | None = None) -> None:
        self._connect_fn: PostgresConnectFn = connect_fn or psycopg.AsyncConnection.connect

    async def extract_batches(self, ctx: ExtractorContext) -> AsyncIterator[list[dict[str, Any]]]:
        if not isinstance(ctx.config, SqlPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to PostgreSQL extractor.",
                phase="extract",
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
                message="PostgreSQL username credential is required for extraction.",
                phase="extract",
            )

        parse_and_quote_sql_object(ctx.object_key, dialect="postgresql")
        select_query, select_params = _build_pg_select_query(
            ctx.object_key,
            ctx.source_fields,
            ctx.primary_key_fields,
            cursor_field_path=ctx.cursor_field_path,
            cursor_operator=ctx.cursor_operator,
            cursor_filter_bound=ctx.cursor_filter_bound,
            resume_keyset_fields=ctx.resume_keyset_fields,
            resume_keyset_values=ctx.resume_keyset_values,
        )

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

        cursor_name = f"db_extract_{ctx.run_id.replace('-', '')[:16]}"
        conn: Any = None
        try:
            async with asyncio.timeout(ctx.timeout_seconds):
                conn = await self._connect_fn(**connect_kwargs)

            async with conn.transaction():
                async with conn.cursor() as prep_cur:
                    await prep_cur.execute("SET TRANSACTION READ ONLY")

                async with conn.cursor(name=cursor_name) as stream_cur:
                    stream_cur.itersize = ctx.batch_size
                    async with asyncio.timeout(ctx.timeout_seconds):
                        if select_params:
                            await stream_cur.execute(select_query, select_params)
                        else:
                            await stream_cur.execute(select_query)

                    while True:
                        if ctx.cancel_event.is_set():
                            return
                        async with asyncio.timeout(ctx.timeout_seconds):
                            raw_rows = await stream_cur.fetchmany(ctx.batch_size)
                        if not raw_rows:
                            break
                        batch = [
                            {col: row[idx] for idx, col in enumerate(ctx.source_fields)}
                            for row in raw_rows
                        ]
                        yield batch
        except SyncExecutionError:
            raise
        except Exception as exc:
            error_code, safe_msg, _ = _classify_postgres_error(exc)
            raise SyncExecutionError(
                error_code=error_code,
                message=safe_msg,
                phase="extract",
            ) from exc
        finally:
            if conn is not None:
                try:
                    await conn.close()
                except Exception as close_exc:
                    logger.debug(
                        "PostgreSQL extractor connection cleanup failed: %s",
                        type(close_exc).__name__,
                    )


class MongoSourceExtractor:
    """Streams MongoDB collection documents in bounded batches using AsyncMongoClient."""

    connector_type: ConnectorType = "MongoDB"

    def __init__(self, client_factory: MongoClientFactory | None = None) -> None:
        if client_factory is None:
            import pymongo

            self._client_factory: MongoClientFactory = pymongo.AsyncMongoClient
        else:
            self._client_factory = client_factory

    async def extract_batches(self, ctx: ExtractorContext) -> AsyncIterator[list[dict[str, Any]]]:
        if not isinstance(ctx.config, MongoDbPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to MongoDB extractor.",
                phase="extract",
            )

        coll_name = validate_mongo_collection_name(ctx.object_key)
        projection: dict[str, int] = {}
        include_id = False
        for field_path in ctx.source_fields:
            validate_mongo_field_path(field_path)
            if field_path == "_id":
                include_id = True
            projection[field_path] = 1
        if not include_id:
            projection["_id"] = 0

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
        cursor: Any = None
        query_filter: dict[str, Any] = {}
        sort_spec: list[tuple[str, int]] = [("_id", 1)]
        if ctx.cursor_field_path is not None:
            validate_mongo_field_path(ctx.cursor_field_path)
            field_cond: dict[str, Any] = {"$ne": None, "$exists": True}
            if ctx.cursor_filter_bound is not None:
                if ctx.cursor_operator not in (">=", ">"):
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Unsupported incremental cursor comparison operator.",
                        phase="extract",
                    )
                mongo_op = "$gte" if ctx.cursor_operator == ">=" else "$gt"
                field_cond[mongo_op] = _to_mongo_cursor_param(ctx.cursor_filter_bound)
            query_filter[ctx.cursor_field_path] = field_cond
            sort_spec = (
                [("_id", 1)]
                if ctx.cursor_field_path == "_id"
                else [(ctx.cursor_field_path, 1), ("_id", 1)]
            )

        if ctx.resume_keyset_fields and ctx.resume_keyset_values:
            rk_fields = ctx.resume_keyset_fields
            rk_vals = [_to_mongo_cursor_param(v) for v in ctx.resume_keyset_values]
            if len(rk_fields) == 1:
                resume_filter: dict[str, Any] = {rk_fields[0]: {"$gt": rk_vals[0]}}
            elif len(rk_fields) == 2:
                f0, f1 = rk_fields
                v0, v1 = rk_vals
                resume_filter = {"$or": [{f0: {"$gt": v0}}, {f0: v0, f1: {"$gt": v1}}]}
            else:
                raise SyncExecutionError(
                    error_code="INVALID_CONFIGURATION",
                    message="MongoDB checkpoint resume supports 1- or 2-field keysets.",
                    phase="extract",
                )
            if query_filter:
                query_filter = {"$and": [query_filter, resume_filter]}
            else:
                query_filter = resume_filter

        try:
            client = self._client_factory(**kwargs)
            collection = client[ctx.config.database][coll_name]
            cursor = (
                collection.find(query_filter, projection)
                .sort(sort_spec)
                .batch_size(ctx.batch_size)
                .max_time_ms(timeout_ms)
            )
            batch: list[dict[str, Any]] = []
            async with asyncio.timeout(ctx.timeout_seconds):
                async for doc in cursor:
                    if ctx.cancel_event.is_set():
                        return
                    batch.append(_normalize_mongo_value(doc))
                    if len(batch) >= ctx.batch_size:
                        yield batch
                        batch = []
            if batch:
                yield batch
        except SyncExecutionError:
            raise
        except Exception as exc:
            error_code, safe_msg, _ = _classify_mongo_error(exc)
            raise SyncExecutionError(
                error_code=error_code,
                message=safe_msg,
                phase="extract",
            ) from exc
        finally:
            if cursor is not None and hasattr(cursor, "close"):
                try:
                    await cursor.close()
                except Exception as close_exc:
                    logger.debug(
                        "MongoDB extractor cursor cleanup failed: %s",
                        type(close_exc).__name__,
                    )
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logger.debug(
                        "MongoDB extractor client cleanup failed: %s",
                        type(close_exc).__name__,
                    )


class MysqlSourceExtractor:
    """Bounded MySQL extractor using PyMySQL SSDictCursor (unit-tested only; live unverified)."""

    connector_type: ConnectorType = "MySQL"

    def __init__(self, connect_fn: MysqlConnectFn | None = None) -> None:
        self._connect_fn: MysqlConnectFn = connect_fn or pymysql.connect

    async def extract_batches(self, ctx: ExtractorContext) -> AsyncIterator[list[dict[str, Any]]]:
        if not isinstance(ctx.config, SqlPersistentConfig):
            raise SyncExecutionError(
                error_code="INVALID_CONFIGURATION",
                message="Invalid configuration provided to MySQL extractor.",
                phase="extract",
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
                message="MySQL username credential is required for extraction.",
                phase="extract",
            )

        quoted_table = parse_and_quote_sql_object(ctx.object_key, dialect="mysql")
        quoted_cols = ", ".join(quote_sql_identifier(c, dialect="mysql") for c in ctx.source_fields)
        mysql_params: list[Any] = []
        where_parts: list[str] = []
        if ctx.cursor_field_path is not None:
            q_cur = quote_sql_identifier(ctx.cursor_field_path, dialect="mysql")
            where_parts.append(f"{q_cur} IS NOT NULL")
            if ctx.cursor_filter_bound is not None:
                if ctx.cursor_operator not in (">=", ">"):
                    raise SyncExecutionError(
                        error_code="INVALID_CURSOR_VALUE",
                        message="Unsupported incremental cursor comparison operator.",
                        phase="extract",
                    )
                where_parts.append(f"{q_cur} {ctx.cursor_operator} %s")
                mysql_params.append(ctx.cursor_filter_bound)
        where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""

        order_fields: list[str] = []
        if ctx.cursor_field_path is not None:
            order_fields.append(ctx.cursor_field_path)
        for pk in ctx.primary_key_fields:
            if pk not in order_fields:
                order_fields.append(pk)
        order_clause = ""
        if order_fields:
            quoted_order = ", ".join(
                f"{quote_sql_identifier(col, dialect='mysql')} ASC" for col in order_fields
            )
            order_clause = f" ORDER BY {quoted_order}"
        select_sql = f"SELECT {quoted_cols} FROM {quoted_table}{where_clause}{order_clause}"  # noqa: S608

        timeout_sec = max(1, math.ceil(ctx.timeout_seconds))
        connect_kwargs: dict[str, Any] = {
            "host": ctx.config.host,
            "port": ctx.config.port,
            "database": ctx.config.database,
            "user": username,
            "connect_timeout": timeout_sec,
            "read_timeout": timeout_sec,
            "cursorclass": pymysql.cursors.SSDictCursor,
        }
        if isinstance(ctx.credentials, SqlStoredCredentials) and ctx.credentials.password:
            connect_kwargs["password"] = ctx.credentials.password.get_secret_value()

        conn: Any = None
        cursor: Any = None
        try:
            conn = await asyncio.to_thread(self._connect_fn, **connect_kwargs)
            cursor = conn.cursor()
            if mysql_params:
                await asyncio.to_thread(cursor.execute, select_sql, tuple(mysql_params))
            else:
                await asyncio.to_thread(cursor.execute, select_sql)
            while True:
                if ctx.cancel_event.is_set():
                    return
                raw_rows = await asyncio.to_thread(cursor.fetchmany, ctx.batch_size)
                if not raw_rows:
                    break
                yield [dict(r) for r in raw_rows]
        except SyncExecutionError:
            raise
        except Exception as exc:
            error_code, safe_msg, _ = _classify_mysql_error(exc)
            raise SyncExecutionError(
                error_code=error_code,
                message=safe_msg,
                phase="extract",
            ) from exc
        finally:
            if cursor is not None:
                try:
                    await asyncio.to_thread(cursor.close)
                except Exception as close_exc:
                    logger.debug(
                        "MySQL extractor cursor cleanup failed: %s",
                        type(close_exc).__name__,
                    )
            if conn is not None:
                try:
                    await asyncio.to_thread(conn.close)
                except Exception as close_exc:
                    logger.debug(
                        "MySQL extractor connection cleanup failed: %s",
                        type(close_exc).__name__,
                    )


class ExtractorRegistry:
    """Registry resolving connector-specific source extractors."""

    def __init__(self, extractors: dict[ConnectorType, SourceExtractor]) -> None:
        self._extractors = dict(extractors)

    def get(self, connector_type: ConnectorType) -> SourceExtractor | None:
        return self._extractors.get(connector_type)


def create_default_extractor_registry() -> ExtractorRegistry:
    """Create the default source extractor registry."""
    return ExtractorRegistry(
        {
            "PostgreSQL": PostgresSourceExtractor(),
            "MongoDB": MongoSourceExtractor(),
            "MySQL": MysqlSourceExtractor(),
        }
    )
