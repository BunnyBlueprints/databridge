#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
API_PORT="${E2E_API_PORT:-18013}"
WEB_PORT="${E2E_WEB_PORT:-14186}"
SRC_SCHEMA="e2e13_src"
DST_SCHEMA="e2e13_dst"
API_PID=""
WEB_PID=""
MANAGED_PG=0
PG_DATA=""
PG_BIN_DIR=""

resolve_pg_bin() {
  if command -v psql >/dev/null 2>&1; then
    dirname "$(command -v psql)"
    return 0
  fi
  if [[ -x "/opt/homebrew/opt/postgresql@16/bin/psql" ]]; then
    echo "/opt/homebrew/opt/postgresql@16/bin"
    return 0
  fi
  if [[ -x "/usr/local/opt/postgresql@16/bin/psql" ]]; then
    echo "/usr/local/opt/postgresql@16/bin"
    return 0
  fi
  echo "Unable to locate psql binary on PATH or standard Homebrew paths." >&2
  return 1
}

resolve_api_python() {
  if [[ -x "${REPO_ROOT}/apps/api/.venv/bin/python" ]]; then
    echo "${REPO_ROOT}/apps/api/.venv/bin/python"
    return 0
  fi
  command -v python3
}

PG_BIN_DIR="$(resolve_pg_bin)"
PSQL_BIN="${PG_BIN_DIR}/psql"
API_PYTHON="$(resolve_api_python)"

cleanup() {
  local ec=$?
  if [[ "$ec" -ne 0 ]] && [[ -f "/tmp/e2e13_api_$$.log" ]]; then
    echo "--- API LOG ---"
    cat "/tmp/e2e13_api_$$.log" || true
  fi
  if [[ "$ec" -ne 0 ]] && [[ -f "/tmp/e2e13_web_$$.log" ]]; then
    echo "--- WEB LOG ---"
    cat "/tmp/e2e13_web_$$.log" || true
  fi
  if [[ -n "$WEB_PID" ]] && kill -0 "$WEB_PID" 2>/dev/null; then
    kill "$WEB_PID" || true
    wait "$WEB_PID" 2>/dev/null || true
  fi
  if [[ -n "$API_PID" ]] && kill -0 "$API_PID" 2>/dev/null; then
    kill "$API_PID" || true
    wait "$API_PID" 2>/dev/null || true
  fi
  if [[ "$MANAGED_PG" -eq 1 ]] && [[ -n "$PG_DATA" ]] && [[ -d "$PG_DATA" ]]; then
    "${PG_BIN_DIR}/pg_ctl" -D "$PG_DATA" stop -m fast >/dev/null 2>&1 || true
    rm -rf "$PG_DATA"
  fi
  rm -f "/tmp/e2e13_api_$$.log" "/tmp/e2e13_web_$$.log"
}
trap cleanup EXIT

if [[ -z "${DATABASE_URL:-}" ]]; then
  MANAGED_PG=1
  PG_PORT="${E2E_PG_PORT:-55447}"
  PG_DATA="/tmp/db_pg_e2e13_$$"
  mkdir -p "$PG_DATA"
  "${PG_BIN_DIR}/initdb" -D "$PG_DATA" -U postgres --auth=trust >/dev/null
  "${PG_BIN_DIR}/pg_ctl" -D "$PG_DATA" -l "$PG_DATA/postgres.log" -o "-p $PG_PORT -k $PG_DATA -h 127.0.0.1" start >/dev/null
  "$PSQL_BIN" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -c "CREATE ROLE databridge WITH SUPERUSER LOGIN PASSWORD 'test_db_pw';" >/dev/null
  "$PSQL_BIN" -h 127.0.0.1 -p "$PG_PORT" -U postgres -d postgres -c "CREATE DATABASE databridge OWNER databridge;" >/dev/null
  export DATABASE_URL="postgresql://databridge:test_db_pw@127.0.0.1:${PG_PORT}/databridge"
  export E2E_PG_HOST="127.0.0.1"
  export E2E_PG_PORT="$PG_PORT"
  export E2E_PG_DB="databridge"
  export E2E_PG_USER="databridge"
  export E2E_PG_PASS="test_db_pw"
else
  eval "$(python3 -c '
import os
from urllib.parse import urlsplit
p = urlsplit(os.environ["DATABASE_URL"])
print(f"export E2E_PG_HOST={p.hostname or \"127.0.0.1\"!r}")
print(f"export E2E_PG_PORT={str(p.port or 5432)!r}")
print(f"export E2E_PG_DB={(p.path.lstrip(\"/\") or \"postgres\")!r}")
print(f"export E2E_PG_USER={(p.username or \"databridge\")!r}")
print(f"export E2E_PG_PASS={(p.password or \"\")!r}")
')"
fi

export APP_ENV="development"
export AUTH_COOKIE_SECURE="false"
export CREDENTIAL_ENCRYPTION_KEYS='{"v1":"MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="}'
export CREDENTIAL_ACTIVE_KEY_ID="v1"
export CORS_ALLOWED_ORIGINS="[\"http://127.0.0.1:${WEB_PORT}\",\"http://localhost:${WEB_PORT}\"]"
export AUTH_TRUSTED_ORIGINS="[\"http://127.0.0.1:${WEB_PORT}\",\"http://localhost:${WEB_PORT}\"]"
export SCHEDULER_ENABLED="true"
export SCHEDULER_POLL_INTERVAL_SECONDS="0.8"
export SCHEDULER_MIN_INTERVAL_SECONDS="1"

cd "${REPO_ROOT}/apps/api"
"$API_PYTHON" -m app.db.cli migrate >/dev/null

# Start with zero users so Step 1 can verify Initialization Required state in UI
"$PSQL_BIN" "$DATABASE_URL" <<SQL >/dev/null
DELETE FROM auth_sessions;
DELETE FROM auth_login_rate_limits;
DELETE FROM security_audit_events;
DELETE FROM users;
DROP SCHEMA IF EXISTS ${SRC_SCHEMA} CASCADE;
DROP SCHEMA IF EXISTS ${DST_SCHEMA} CASCADE;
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

"$API_PYTHON" -m uvicorn app.main:app --app-dir src --host 127.0.0.1 --port "$API_PORT" >"/tmp/e2e13_api_$$.log" 2>&1 &
API_PID=$!

for _ in $(seq 1 40); do
  if curl --noproxy '*' -fsS "http://127.0.0.1:${API_PORT}/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

cd "${REPO_ROOT}/apps/web"
VITE_API_BASE_URL="http://127.0.0.1:${API_PORT}" npm run build >/dev/null
npx vite preview --host 127.0.0.1 --port "$WEB_PORT" >"/tmp/e2e13_web_$$.log" 2>&1 &
WEB_PID=$!

for _ in $(seq 1 40); do
  if curl --noproxy '*' -fsS "http://127.0.0.1:${WEB_PORT}/" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

E2E_API_BASE="http://127.0.0.1:${API_PORT}" \
E2E_WEB_BASE="http://127.0.0.1:${WEB_PORT}" \
E2E_SRC_SCHEMA="$SRC_SCHEMA" \
E2E_DST_SCHEMA="$DST_SCHEMA" \
E2E_DB_URL="$DATABASE_URL" \
E2E_PSQL_BIN="$PSQL_BIN" \
E2E_API_DIR="${REPO_ROOT}/apps/api" \
E2E_API_PYTHON="$API_PYTHON" \
node "${REPO_ROOT}/scripts/e2e_task13_authentication.mjs"

# Restore clean default production bundle without fixed E2E API origin
cd "${REPO_ROOT}/apps/web"
unset VITE_API_BASE_URL
npm run build >/dev/null
echo "ALL_E2E_13_DONE"
