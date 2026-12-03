#!/usr/bin/env bash
set -euo pipefail

# DataBridge PostgreSQL Metadata Backup Script
# Usage:
#   DATABASE_URL="postgresql://..." bash scripts/backup_metadata.sh /path/to/databridge_meta.dump [--force]
#
# Notes:
# - Backs up ONLY the internal DataBridge metadata PostgreSQL database
#   (connections, encrypted credentials, discovered schemas, mappings, pipelines,
#   cursors, sync_runs, checkpoints, execution logs, schedules, jobs, worker state,
#   users, password hashes, and security_audit_events).
# - Note: auth_sessions rows are invalidated automatically on restore.
# - Does NOT back up external source or destination databases.
# - Store CREDENTIAL_ENCRYPTION_KEYS and CREDENTIAL_ACTIVE_KEY_ID separately;
#   encrypted credentials in connection_credentials require the original keyring.

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <output-dump-path> [--force]" >&2
  exit 2
fi

OUT_PATH="$1"
FORCE="${2:-}"

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "Error: DATABASE_URL environment variable is required." >&2
  exit 1
fi

if ! command -v pg_dump >/dev/null 2>&1; then
  echo "Error: pg_dump is not installed or not on PATH." >&2
  exit 1
fi

if [[ -e "$OUT_PATH" && "$FORCE" != "--force" ]]; then
  echo "Error: Output file '$OUT_PATH' already exists. Pass --force to overwrite." >&2
  exit 1
fi

mkdir -p "$(dirname "$OUT_PATH")"
TMP_PATH="${OUT_PATH}.tmp.$$"
trap 'rm -f "$TMP_PATH"' EXIT

echo "Creating DataBridge metadata backup (external source/destination DBs are NOT included)..."
pg_dump \
  --format=custom \
  --compress=6 \
  --no-owner \
  --no-privileges \
  --file="$TMP_PATH" \
  "$DATABASE_URL"

chmod 600 "$TMP_PATH"
mv "$TMP_PATH" "$OUT_PATH"
trap - EXIT

echo "Metadata backup completed: $OUT_PATH"
echo "Reminder: Back up CREDENTIAL_ENCRYPTION_KEYS and CREDENTIAL_ACTIVE_KEY_ID separately."
