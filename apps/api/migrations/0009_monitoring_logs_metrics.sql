-- Forward-only migration adding durable structured execution logs, retention indexes,
-- global monitoring filter indexes, and timing breakdown fields on sync_runs for Task 10.

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS extract_duration_ms BIGINT NULL
        CHECK (extract_duration_ms IS NULL OR extract_duration_ms >= 0),
    ADD COLUMN IF NOT EXISTS transform_duration_ms BIGINT NULL
        CHECK (transform_duration_ms IS NULL OR transform_duration_ms >= 0),
    ADD COLUMN IF NOT EXISTS write_duration_ms BIGINT NULL
        CHECK (write_duration_ms IS NULL OR write_duration_ms >= 0),
    ADD COLUMN IF NOT EXISTS retry_backoff_duration_ms BIGINT NULL
        CHECK (retry_backoff_duration_ms IS NULL OR retry_backoff_duration_ms >= 0),
    ADD COLUMN IF NOT EXISTS recovery_duration_ms BIGINT NULL
        CHECK (recovery_duration_ms IS NULL OR recovery_duration_ms >= 0),
    ADD COLUMN IF NOT EXISTS attempted_batches INTEGER NOT NULL DEFAULT 0
        CHECK (attempted_batches >= 0),
    ADD COLUMN IF NOT EXISTS retried_batches INTEGER NOT NULL DEFAULT 0
        CHECK (retried_batches >= 0),
    ADD COLUMN IF NOT EXISTS replayed_batches INTEGER NOT NULL DEFAULT 0
        CHECK (replayed_batches >= 0);

CREATE INDEX IF NOT EXISTS ix_sync_runs_global_history
    ON sync_runs (created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_status_created
    ON sync_runs (status, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_mode_created
    ON sync_runs (sync_mode, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_src_dst_conn
    ON sync_runs (source_connection_id, destination_connection_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sync_execution_logs (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES sync_runs (id) ON DELETE RESTRICT,
    pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE RESTRICT,
    sequence_no BIGINT NOT NULL CHECK (sequence_no >= 1),
    severity VARCHAR(16) NOT NULL CHECK (
        severity IN ('DEBUG', 'INFO', 'WARNING', 'ERROR')
    ),
    event_code VARCHAR(64) NOT NULL CHECK (char_length(btrim(event_code)) > 0),
    phase VARCHAR(24) NULL CHECK (
        phase IS NULL OR phase IN (
            'plan',
            'extract',
            'transform',
            'write',
            'checkpoint',
            'retry',
            'recovery',
            'cursor',
            'lifecycle'
        )
    ),
    message VARCHAR(1000) NOT NULL CHECK (char_length(btrim(message)) > 0),
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_sync_exec_logs_run_seq UNIQUE (run_id, sequence_no)
);

CREATE INDEX IF NOT EXISTS ix_sync_exec_logs_run_chronological
    ON sync_execution_logs (run_id, event_at ASC, sequence_no ASC);

CREATE INDEX IF NOT EXISTS ix_sync_exec_logs_run_sev_code
    ON sync_execution_logs (run_id, severity, event_code, event_at ASC, sequence_no ASC);

CREATE INDEX IF NOT EXISTS ix_sync_exec_logs_pipeline_event_at
    ON sync_execution_logs (pipeline_id, event_at DESC, sequence_no DESC);

CREATE INDEX IF NOT EXISTS ix_sync_exec_logs_retention
    ON sync_execution_logs (event_at ASC);
