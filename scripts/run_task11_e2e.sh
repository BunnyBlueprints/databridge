#!/usr/bin/env bash
set -euo pipefail

PG_BIN="/opt/homebrew/opt/postgresql@16/bin"
PG_DATA="/tmp/db_pg_e2e11_$$"
PG_PORT=55437
API_PORT=18011
WEB_PORT=14184
API_PID=""
WEB_PID=""
SRC_SCHEMA="e2e11_src"
DST_SCHEMA="e2e11_dst"
STATE_FILE="/tmp/e2e11_state_$$.json"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

cleanup() {
  local ec=$?
  if [[ "$ec" -ne 0 ]] && [[ -f "/tmp/e2e11_api1_$$.log" ]]; then
    echo "--- API1 LOG ---"
    cat "/tmp/e2e11_api1_$$.log" || true
  fi
  if [[ "$ec" -ne 0 ]] && [[ -f "/tmp/e2e11_api2_$$.log" ]]; then
    echo "--- API2 LOG ---"
    cat "/tmp/e2e11_api2_$$.log" || true
  fi
  if [[ -n "$WEB_PID" ]] && kill -0 "$WEB_PID" 2>/dev/null; then
    kill "$WEB_PID" || true
    wait "$WEB_PID" 2>/dev/null || true
  fi
  if [[ -n "$API_PID" ]] && kill -0 "$API_PID" 2>/dev/null; then
    kill "$API_PID" || true
    wait "$API_PID" 2>/dev/null || true
  fi
  if [[ -d "$PG_DATA" ]]; then
    "$PG_BIN/pg_ctl" -D "$PG_DATA" stop -m fast >/dev/null 2>&1 || true
    rm -rf "$PG_DATA"
  fi
  rm -f "/tmp/e2e11_api1_$$.log" "/tmp/e2e11_api2_$$.log" "/tmp/e2e11_web_$$.log" "$STATE_FILE"
}
trap cleanup EXIT

mkdir -p "$PG_DATA"
"$PG_BIN/initdb" -D "$PG_DATA" -U postgres --auth=trust >/dev/null
"$PG_BIN/pg_ctl" -D "$PG_DATA" -l "$PG_DATA/postgres.log" -o "-p $PG_PORT -k $PG_DATA" start >/dev/null
"$PG_BIN/psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -c "CREATE ROLE databridge WITH SUPERUSER LOGIN PASSWORD 'test_db_pw';" >/dev/null
"$PG_BIN/psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -c "CREATE DATABASE databridge OWNER databridge;" >/dev/null

export DATABASE_URL="postgresql://databridge:test_db_pw@127.0.0.1:${PG_PORT}/databridge"
export CREDENTIAL_ENCRYPTION_KEYS='{"v1":"MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="}'
export CREDENTIAL_ACTIVE_KEY_ID="v1"
export CORS_ALLOWED_ORIGINS="[\"http://127.0.0.1:${WEB_PORT}\",\"http://localhost:${WEB_PORT}\"]"
export SCHEDULER_ENABLED="true"
export SCHEDULER_POLL_INTERVAL_SECONDS="1.0"
export SCHEDULER_MIN_INTERVAL_SECONDS="5"

cd "${REPO_ROOT}/apps/api"
uv run python -c "
import asyncio
from app.core.config import get_settings
from app.db.pool import DatabaseManager
from app.db.migrations import MigrationRunner
async def main():
    m = DatabaseManager(get_settings())
    await m.startup()
    await MigrationRunner(m).apply_pending()
    await m.shutdown()
asyncio.run(main())
"

"$PG_BIN/psql" "$DATABASE_URL" <<SQL >/dev/null
CREATE SCHEMA ${SRC_SCHEMA};
CREATE TABLE ${SRC_SCHEMA}.orders_src (
  id INTEGER PRIMARY KEY,
  customer_email TEXT NOT NULL,
  total_cents INTEGER NOT NULL
);
INSERT INTO ${SRC_SCHEMA}.orders_src (id, customer_email, total_cents) VALUES
  (1, 'alice@example.com', 100),
  (2, 'bob@example.com', 200);

CREATE SCHEMA ${DST_SCHEMA};
CREATE TABLE ${DST_SCHEMA}.orders_dst (
  id INTEGER PRIMARY KEY,
  customer_email TEXT NOT NULL,
  total_cents INTEGER NOT NULL
);
SQL

# Phase 1 Uvicorn with live scheduler enabled
uv run uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT" >"/tmp/e2e11_api1_$$.log" 2>&1 &
API_PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${API_PORT}/health/live" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

cd "${REPO_ROOT}/apps/web"
VITE_API_BASE_URL="http://127.0.0.1:${API_PORT}" npm run build >/dev/null
npx vite preview --host 127.0.0.1 --port "$WEB_PORT" >"/tmp/e2e11_web_$$.log" 2>&1 &
WEB_PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${WEB_PORT}/" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

E2E_PHASE="part1" \
E2E_STATE_FILE="$STATE_FILE" \
E2E_API_BASE="http://127.0.0.1:${API_PORT}" \
E2E_WEB_BASE="http://127.0.0.1:${WEB_PORT}" \
E2E_PG_HOST="127.0.0.1" \
E2E_PG_PORT="$PG_PORT" \
E2E_PG_DB="databridge" \
E2E_PG_USER="databridge" \
E2E_PG_PASS="test_db_pw" \
E2E_SRC_SCHEMA="$SRC_SCHEMA" \
E2E_DST_SCHEMA="$DST_SCHEMA" \
E2E_DB_URL="$DATABASE_URL" \
E2E_PSQL_BIN="${PG_BIN}/psql" \
node "${REPO_ROOT}/scripts/e2e_task11_scheduling.mjs"

echo "--- Restarting Uvicorn API server to verify Task 11 startup schedule recovery ---"
kill "$API_PID" || true
wait "$API_PID" 2>/dev/null || true
API_PID=""

cd "${REPO_ROOT}/apps/api"
uv run uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT" >"/tmp/e2e11_api2_$$.log" 2>&1 &
API_PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${API_PORT}/health/live" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

E2E_PHASE="part2" \
E2E_STATE_FILE="$STATE_FILE" \
E2E_API_BASE="http://127.0.0.1:${API_PORT}" \
E2E_WEB_BASE="http://127.0.0.1:${WEB_PORT}" \
E2E_PG_HOST="127.0.0.1" \
E2E_PG_PORT="$PG_PORT" \
E2E_PG_DB="databridge" \
E2E_PG_USER="databridge" \
E2E_PG_PASS="test_db_pw" \
E2E_SRC_SCHEMA="$SRC_SCHEMA" \
E2E_DST_SCHEMA="$DST_SCHEMA" \
E2E_DB_URL="$DATABASE_URL" \
E2E_PSQL_BIN="${PG_BIN}/psql" \
node "${REPO_ROOT}/scripts/e2e_task11_scheduling.mjs"

# Restore clean default Vite build without VITE_API_BASE_URL
cd "${REPO_ROOT}/apps/web"
unset VITE_API_BASE_URL
npm run build >/dev/null
echo "ALL_E2E_11_DONE"
