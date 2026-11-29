-- Forward-only migration adding durable batch checkpoints, retry tracking, recovery leases,
-- and intervention-required states for Task 09 execution reliability.

ALTER TABLE sync_runs
    DROP CONSTRAINT IF EXISTS sync_runs_status_check;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_sync_runs_status'
          AND conrelid = 'sync_runs'::regclass
    ) THEN
        ALTER TABLE sync_runs
            ADD CONSTRAINT ck_sync_runs_status
            CHECK (
                status IN (
                    'pending',
                    'running',
                    'retrying',
                    'recovering',
                    'completed',
                    'failed',
                    'cancelled',
                    'intervention_required'
                )
            );
    END IF;
END $$;

DROP INDEX IF EXISTS uq_sync_runs_active_per_pipeline;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_runs_active_per_pipeline
    ON sync_runs (pipeline_id)
    WHERE status IN ('pending', 'running', 'retrying', 'recovering');

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS retry_attempt INTEGER NOT NULL DEFAULT 0 CHECK (retry_attempt >= 0),
    ADD COLUMN IF NOT EXISTS max_retries INTEGER NOT NULL DEFAULT 0 CHECK (max_retries >= 0),
    ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS last_retry_error_code VARCHAR(64) NULL,
    ADD COLUMN IF NOT EXISTS recovery_claim_id UUID NULL,
    ADD COLUMN IF NOT EXISTS recovery_lease_expires_at TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS recovery_count INTEGER NOT NULL DEFAULT 0 CHECK (recovery_count >= 0),
    ADD COLUMN IF NOT EXISTS last_resumed_at TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS resumed_from_checkpoint_seq INTEGER NULL,
    ADD COLUMN IF NOT EXISTS idempotency_mode VARCHAR(48) NULL,
    ADD COLUMN IF NOT EXISTS intervention_reason TEXT NULL,
    ADD COLUMN IF NOT EXISTS intervention_action_at TIMESTAMPTZ NULL;

CREATE INDEX IF NOT EXISTS ix_sync_runs_recovery_scan
    ON sync_runs (status, recovery_lease_expires_at)
    WHERE status IN ('pending', 'running', 'retrying', 'recovering');

CREATE TABLE IF NOT EXISTS sync_checkpoints (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES sync_runs (id) ON DELETE RESTRICT,
    pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE RESTRICT,
    sequence_no INTEGER NOT NULL CHECK (sequence_no >= 1),
    idempotency_key VARCHAR(128) NOT NULL CHECK (char_length(btrim(idempotency_key)) > 0),
    checkpoint_state VARCHAR(24) NOT NULL CHECK (
        checkpoint_state IN (
            'pending',
            'processing',
            'committed',
            'failed',
            'retry_pending',
            'ambiguous'
        )
    ),
    source_boundary JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(source_boundary) = 'object'
    ),
    snapshot_fingerprint CHAR(64) NOT NULL CHECK (
        char_length(snapshot_fingerprint) = 64
        AND snapshot_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    rows_extracted INTEGER NOT NULL DEFAULT 0 CHECK (rows_extracted >= 0),
    rows_transformed INTEGER NOT NULL DEFAULT 0 CHECK (rows_transformed >= 0),
    rows_inserted INTEGER NOT NULL DEFAULT 0 CHECK (rows_inserted >= 0),
    rows_updated INTEGER NOT NULL DEFAULT 0 CHECK (rows_updated >= 0),
    rows_skipped INTEGER NOT NULL DEFAULT 0 CHECK (rows_skipped >= 0),
    rows_failed INTEGER NOT NULL DEFAULT 0 CHECK (rows_failed >= 0),
    write_outcome VARCHAR(32) NOT NULL DEFAULT 'not_started' CHECK (
        write_outcome IN (
            'not_started',
            'in_flight',
            'committed',
            'rolled_back',
            'failed',
            'ambiguous'
        )
    ),
    idempotency_strategy VARCHAR(48) NOT NULL CHECK (char_length(btrim(idempotency_strategy)) > 0),
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    error_code VARCHAR(64) NULL,
    error_message TEXT NULL,
    recovery_metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(recovery_metadata) = 'object'
    ),
    committed_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_sync_checkpoints_run_seq UNIQUE (run_id, sequence_no),
    CONSTRAINT uq_sync_checkpoints_run_idem UNIQUE (run_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ix_sync_checkpoints_pipeline_created
    ON sync_checkpoints (pipeline_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_sync_checkpoints_run_state
    ON sync_checkpoints (run_id, checkpoint_state, sequence_no);
