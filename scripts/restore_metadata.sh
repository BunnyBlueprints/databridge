#!/usr/bin/env bash
set -euo pipefail

# DataBridge PostgreSQL Metadata Restore Script
# Usage:
#   DATABASE_URL="postgresql://..." bash scripts/restore_metadata.sh /path/to/databridge_meta.dump --yes-restore
#
# Safety Requirements:
# - Requires explicit --yes-restore because restore replaces metadata tables via --clean --if-exists.
# - Refuses restore when SCHEDULER_ENABLED=true, live worker_instances / active sync_runs exist,
#   or another application database client session is currently connected.
# - Neutralizes any restored non-terminal sync_runs ('pending', 'running', 'retrying',
#   'recovering') into 'intervention_required', cancels pending/claimed scheduled_execution_jobs
#   so restored state cannot auto-trigger external writes without explicit operator authorization,
#   and invalidates all restored auth_sessions so pre-backup cookies cannot authenticate.
# - Keep SCHEDULER_ENABLED=false and EXECUTION_AUTO_RECOVERY_ON_STARTUP=false during initial
#   restore verification, and provide the matching CREDENTIAL_ENCRYPTION_KEYS keyring.

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <input-dump-path> --yes-restore" >&2
  exit 2
fi

DUMP_PATH="$1"
CONFIRM="$2"

if [[ "$CONFIRM" != "--yes-restore" ]]; then
  echo "Error: Destructive restore aborted. Re-run with --yes-restore once application servers are stopped." >&2
  exit 2
fi

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "Error: DATABASE_URL environment variable is required." >&2
  exit 1
fi

if [[ "${SCHEDULER_ENABLED:-false}" == "true" ]]; then
  echo "Error: Refusing restore while SCHEDULER_ENABLED=true. Disable scheduling until restore verification completes." >&2
  exit 1
fi

if [[ ! -f "$DUMP_PATH" ]]; then
  echo "Error: Backup file '$DUMP_PATH' not found." >&2
  exit 1
fi

if ! command -v pg_restore >/dev/null 2>&1; then
  echo "Error: pg_restore is not installed or not on PATH." >&2
  exit 1
fi

if ! command -v psql >/dev/null 2>&1; then
  echo "Error: psql is not installed or not on PATH." >&2
  exit 1
fi

# Verify target database has no live DataBridge workers, active runs, or open client sessions
PRECHECK_BLOCKER="$(psql "$DATABASE_URL" -qAt -v ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE
  v_clients INTEGER := 0;
  v_workers INTEGER := 0;
  v_runs INTEGER := 0;
BEGIN
  SELECT COUNT(*)
    INTO v_clients
  FROM pg_stat_activity
  WHERE datname = current_database()
    AND pid <> pg_backend_pid()
    AND backend_type = 'client backend';

  IF v_clients > 0 THEN
    RAISE EXCEPTION 'ACTIVE_DB_SESSIONS:%', v_clients;
  END IF;

  IF to_regclass('public.worker_instances') IS NOT NULL THEN
    SELECT COUNT(*)
      INTO v_workers
    FROM worker_instances
    WHERE status = 'active' AND lease_expires_at >= NOW();
    IF v_workers > 0 THEN
      RAISE EXCEPTION 'ACTIVE_WORKERS:%', v_workers;
    END IF;
  END IF;

  IF to_regclass('public.sync_runs') IS NOT NULL THEN
    SELECT COUNT(*)
      INTO v_runs
    FROM sync_runs
    WHERE status IN ('pending', 'running', 'retrying', 'recovering');
    IF v_runs > 0 THEN
      RAISE EXCEPTION 'ACTIVE_SYNC_RUNS:%', v_runs;
    END IF;
  END IF;
END $$;
SELECT 'OK';
SQL
)"

if [[ "$PRECHECK_BLOCKER" != "OK" ]]; then
  echo "Error: Target database failed pre-restore safety check ($PRECHECK_BLOCKER). Stop all DataBridge processes first." >&2
  exit 1
fi

echo "Restoring DataBridge metadata from $DUMP_PATH..."
pg_restore \
  --clean \
  --if-exists \
  --no-owner \
  --no-privileges \
  --single-transaction \
  --exit-on-error \
  --dbname="$DATABASE_URL" \
  "$DUMP_PATH"

# Neutralize restored in-flight/queued runtime records so restore NEVER auto-triggers external writes
psql "$DATABASE_URL" -q -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;

DO $$
BEGIN
  IF to_regclass('public.auth_sessions') IS NOT NULL THEN
    DELETE FROM auth_sessions;
  END IF;

  IF to_regclass('public.worker_instances') IS NOT NULL THEN
    UPDATE worker_instances
    SET status = 'stopped',
        lease_expires_at = NOW()
    WHERE status = 'active';
  END IF;

  IF to_regclass('public.scheduled_execution_jobs') IS NOT NULL THEN
    UPDATE scheduled_execution_jobs
    SET job_status = 'cancelled',
        reason_code = 'RESTORE_SAFETY_CANCELLED',
        reason_message = 'Queued scheduled job cancelled during metadata restore verification.',
        claim_id = NULL,
        claim_expires_at = NULL,
        completed_at = COALESCE(completed_at, NOW()),
        updated_at = NOW()
    WHERE job_status IN ('pending', 'claimed');
  END IF;

  IF to_regclass('public.sync_checkpoints') IS NOT NULL THEN
    UPDATE sync_checkpoints
    SET checkpoint_state = 'ambiguous',
        write_outcome = 'ambiguous',
        error_code = COALESCE(error_code, 'RESTORE_INTERVENTION_REQUIRED'),
        error_message = COALESCE(
          error_message,
          'Batch was in flight when metadata backup was taken; explicit operator review required.'
        ),
        updated_at = NOW()
    WHERE checkpoint_state = 'processing';
  END IF;

  IF to_regclass('public.sync_runs') IS NOT NULL THEN
    UPDATE sync_runs
    SET status = 'intervention_required',
        error_code = 'RESTORE_INTERVENTION_REQUIRED',
        error_message = 'Execution was non-terminal at metadata backup time and was halted safely during restore.',
        error_phase = COALESCE(error_phase, 'lifecycle'),
        intervention_reason = 'Restored non-terminal run requires explicit operator authorization via manual recovery before resuming.',
        next_retry_at = NULL,
        owner_instance_id = NULL,
        recovery_claim_id = NULL,
        recovery_lease_expires_at = NULL,
        updated_at = NOW()
    WHERE status IN ('pending', 'running', 'retrying', 'recovering');
  END IF;
END $$;

COMMIT;
SQL

echo "Metadata restore completed cleanly."
echo "Restored non-terminal runs have been safely halted as intervention_required."
echo "All restored authentication sessions have been invalidated; users must sign in again."
echo "Keep SCHEDULER_ENABLED=false and EXECUTION_AUTO_RECOVERY_ON_STARTUP=false while verifying restored state."
