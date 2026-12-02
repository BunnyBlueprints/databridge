"""Controlled local PostgreSQL -> PostgreSQL synchronization benchmark for DataBridge."""

import json
import os
import resource
import tracemalloc
import uuid
from urllib.parse import urlsplit

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql

from app.core.config import Settings
from app.db.migrations import MigrationRunner
from app.db.pool import DatabaseManager
from app.main import create_app

_TEST_MASTER_KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _pg_payload(db_url: str, name: str) -> dict[str, object]:
    p = urlsplit(db_url)
    return {
        "name": name,
        "connectorType": "PostgreSQL",
        "config": {
            "host": p.hostname or "127.0.0.1",
            "port": int(p.port or 5432),
            "database": p.path.lstrip("/") or "postgres",
        },
        "credentials": {
            "username": p.username or "postgres",
            "password": p.password or "postgres",
        },
    }


async def _apply_migrations(db_url: str) -> None:
    mgr = DatabaseManager(Settings(database_url=db_url))  # type: ignore[arg-type]
    await mgr.startup()
    try:
        await MigrationRunner(mgr).apply_pending()
    finally:
        await mgr.shutdown()


def run_benchmarks(db_url: str, row_counts: tuple[int, ...] = (1_000, 10_000, 100_000)) -> list[dict[str, object]]:
    import asyncio

    asyncio.run(_apply_migrations(db_url))
    schema = f"bench_{uuid.uuid4().hex[:8]}"
    results: list[dict[str, object]] = []

    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {sch}").format(sch=sql.Identifier(schema)))
        for count in row_counts:
            conn.execute(
                sql.SQL(
                    """
                    CREATE TABLE {sch}.src_{n} (
                        id INT PRIMARY KEY,
                        email TEXT NOT NULL,
                        amount NUMERIC(12,2) NOT NULL
                    );
                    CREATE TABLE {sch}.dst_{n} (
                        id INT PRIMARY KEY,
                        email TEXT NOT NULL,
                        amount NUMERIC(12,2) NOT NULL
                    );
                    INSERT INTO {sch}.src_{n} (id, email, amount)
                    SELECT g, 'user_' || g || '@example.com', (g::numeric / 10.0)
                    FROM generate_series(1, {cnt}) AS g;
                    """
                ).format(
                    sch=sql.Identifier(schema),
                    n=sql.SQL(str(count)),
                    cnt=sql.Literal(count),
                )
            )

    settings = Settings(
        database_url=db_url,  # type: ignore[arg-type]
        credential_encryption_keys=f'{{"v1":"{_TEST_MASTER_KEY_B64}"}}',  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=False,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            src_c = client.post("/api/v1/connections", json=_pg_payload(db_url, f"Bench Src {schema}")).json()
            dst_c = client.post("/api/v1/connections", json=_pg_payload(db_url, f"Bench Dst {schema}")).json()
            client.post(
                f"/api/v1/connections/{src_c['id']}/discover",
                json={"options": {"includeSchemas": [schema]}},
            )
            client.post(
                f"/api/v1/connections/{dst_c['id']}/discover",
                json={"options": {"includeSchemas": [schema]}},
            )

            for count in row_counts:
                mp = client.post(
                    "/api/v1/mappings",
                    json={
                        "name": f"Bench Map {count} {schema}",
                        "sourceConnectionId": src_c["id"],
                        "sourceObjectKey": f"{schema}.src_{count}",
                        "destinationConnectionId": dst_c["id"],
                        "destinationObjectKey": f"{schema}.dst_{count}",
                        "rules": [
                            {"mappingType": "direct", "sourceFieldPath": "id", "destinationFieldPath": "id", "ordinalPosition": 1},
                            {"mappingType": "direct", "sourceFieldPath": "email", "destinationFieldPath": "email", "ordinalPosition": 2},
                            {"mappingType": "direct", "sourceFieldPath": "amount", "destinationFieldPath": "amount", "ordinalPosition": 3},
                        ],
                    },
                ).json()
                client.post(f"/api/v1/mappings/{mp['id']}/validate")
                pipe = client.post(
                    "/api/v1/pipelines",
                    json={
                        "name": f"Bench Pipe {count} {schema}",
                        "sourceConnectionId": src_c["id"],
                        "sourceObjectKey": f"{schema}.src_{count}",
                        "destinationConnectionId": dst_c["id"],
                        "destinationObjectKey": f"{schema}.dst_{count}",
                        "mappingId": mp["id"],
                        "syncMode": "full",
                        "syncConfig": {"batchSize": 2000},
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"], "commitPerBatch": True},
                    },
                ).json()
                client.post(f"/api/v1/pipelines/{pipe['id']}/validate")

                tracemalloc.start()
                run = client.post(
                    f"/api/v1/pipelines/{pipe['id']}/runs",
                    json={"waitForCompletion": True},
                ).json()
                _curr, peak_alloc_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                with psycopg.connect(db_url) as conn:
                    dest_count = conn.execute(
                        sql.SQL("SELECT COUNT(*) FROM {sch}.dst_{n}").format(
                            sch=sql.Identifier(schema),
                            n=sql.SQL(str(count)),
                        )
                    ).fetchone()[0]

                dur_ms = int(run["durationMs"] or 1)
                rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                results.append(
                    {
                        "datasetRows": count,
                        "status": run["status"],
                        "durationMs": dur_ms,
                        "rowsPerSecond": round(count / max(0.001, dur_ms / 1000.0), 1),
                        "batchesCompleted": run["counters"]["batchesCompleted"],
                        "destinationCount": dest_count,
                        "peakPyTracedMiB": round(peak_alloc_bytes / (1024 * 1024), 2),
                        "processMaxRssRaw": rss_kb,
                        "error": run.get("error"),
                    }
                )
    finally:
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {sch} CASCADE").format(sch=sql.Identifier(schema)))

    return results


if __name__ == "__main__":
    db_url = os.environ["DATABRIDGE_TEST_DATABASE_URL"]
    output = run_benchmarks(db_url)
    print(json.dumps(output, indent=2))
