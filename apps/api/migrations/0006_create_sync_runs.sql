-- Forward-only migration creating durable execution run records (`sync_runs`).
-- Preserves non-destructive pipeline archival via ON DELETE RESTRICT on pipeline_id
-- and enforces strict single active run per pipeline via a partial unique index.

CREATE TABLE IF NOT EXISTS sync_runs (
    id UUID PRIMARY KEY,
    pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE RESTRICT,
    pipeline_version INTEGER NOT NULL CHECK (pipeline_version >= 1),
    mapping_id UUID NOT NULL,
    mapping_version INTEGER NOT NULL CHECK (mapping_version >= 1),
    trigger_type VARCHAR(24) NOT NULL CHECK (trigger_type IN ('manual')),
    status VARCHAR(24) NOT NULL CHECK (
        status IN ('pending', 'running', 'completed', 'failed', 'cancelled')
    ),
    sync_mode VARCHAR(24) NOT NULL CHECK (sync_mode IN ('full')),
    write_strategy VARCHAR(32) NOT NULL CHECK (write_strategy IN ('insert_only', 'upsert')),
    source_connection_id UUID NOT NULL,
    source_object_key VARCHAR(512) NOT NULL CHECK (char_length(btrim(source_object_key)) > 0),
    destination_connection_id UUID NOT NULL,
    destination_object_key VARCHAR(512) NOT NULL CHECK (
        char_length(btrim(destination_object_key)) > 0
    ),
    execution_snapshot JSONB NOT NULL CHECK (jsonb_typeof(execution_snapshot) = 'object'),
    rows_extracted BIGINT NOT NULL DEFAULT 0 CHECK (rows_extracted >= 0),
    rows_transformed BIGINT NOT NULL DEFAULT 0 CHECK (rows_transformed >= 0),
    rows_inserted BIGINT NOT NULL DEFAULT 0 CHECK (rows_inserted >= 0),
    rows_updated BIGINT NOT NULL DEFAULT 0 CHECK (rows_updated >= 0),
    rows_skipped BIGINT NOT NULL DEFAULT 0 CHECK (rows_skipped >= 0),
    rows_failed BIGINT NOT NULL DEFAULT 0 CHECK (rows_failed >= 0),
    batches_completed INTEGER NOT NULL DEFAULT 0 CHECK (batches_completed >= 0),
    duration_ms INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_code VARCHAR(64) NULL,
    error_message TEXT NULL,
    error_phase VARCHAR(32) NULL,
    execution_metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(execution_metadata) = 'object'
    ),
    cancel_requested_at TIMESTAMPTZ NULL,
    started_at TIMESTAMPTZ NULL,
    finished_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_runs_active_per_pipeline
    ON sync_runs (pipeline_id)
    WHERE status IN ('pending', 'running');

CREATE INDEX IF NOT EXISTS ix_sync_runs_pipeline_created
    ON sync_runs (pipeline_id, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_status_created
    ON sync_runs (status, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_created_id
    ON sync_runs (created_at DESC, id DESC);
