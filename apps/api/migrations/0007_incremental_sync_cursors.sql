-- Forward-only migration enabling persisted incremental pipeline execution and cursor state.
-- Preserves full Task 04-07 compatibility while adding durable per-pipeline cursor tracking.

ALTER TABLE sync_runs
    DROP CONSTRAINT IF EXISTS sync_runs_sync_mode_check;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_sync_runs_sync_mode'
          AND conrelid = 'sync_runs'::regclass
    ) THEN
        ALTER TABLE sync_runs
            ADD CONSTRAINT ck_sync_runs_sync_mode
            CHECK (sync_mode IN ('full', 'incremental'));
    END IF;
END $$;

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS cursor_strategy VARCHAR(24) NULL,
    ADD COLUMN IF NOT EXISTS cursor_field_path VARCHAR(512) NULL,
    ADD COLUMN IF NOT EXISTS cursor_before TEXT NULL,
    ADD COLUMN IF NOT EXISTS cursor_after TEXT NULL,
    ADD COLUMN IF NOT EXISTS cursor_advanced BOOLEAN NOT NULL DEFAULT FALSE;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_sync_runs_cursor_strategy'
          AND conrelid = 'sync_runs'::regclass
    ) THEN
        ALTER TABLE sync_runs
            ADD CONSTRAINT ck_sync_runs_cursor_strategy
            CHECK (cursor_strategy IS NULL OR cursor_strategy IN ('timestamp', 'monotonic_id'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_sync_runs_mode_created
    ON sync_runs (sync_mode, created_at DESC);

CREATE TABLE IF NOT EXISTS pipeline_cursor_states (
    pipeline_id UUID PRIMARY KEY REFERENCES pipelines (id) ON DELETE RESTRICT,
    cursor_field_path VARCHAR(512) NOT NULL CHECK (char_length(btrim(cursor_field_path)) > 0),
    cursor_strategy VARCHAR(24) NOT NULL CHECK (cursor_strategy IN ('timestamp', 'monotonic_id')),
    cursor_canonical_type VARCHAR(24) NOT NULL CHECK (
        cursor_canonical_type IN ('datetime', 'date', 'integer', 'number')
    ),
    last_committed_cursor TEXT NULL,
    cursor_config_fingerprint VARCHAR(64) NOT NULL CHECK (
        char_length(cursor_config_fingerprint) = 64
        AND cursor_config_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    pipeline_version INTEGER NOT NULL CHECK (pipeline_version >= 1),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK (state_version >= 1),
    last_run_id UUID NULL REFERENCES sync_runs (id) ON DELETE RESTRICT,
    reset_count INTEGER NOT NULL DEFAULT 0 CHECK (reset_count >= 0),
    last_reset_at TIMESTAMPTZ NULL,
    last_committed_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_pipeline_cursor_states_last_run
    ON pipeline_cursor_states (last_run_id)
    WHERE last_run_id IS NOT NULL;
