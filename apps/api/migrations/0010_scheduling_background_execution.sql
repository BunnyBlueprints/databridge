-- Forward-only migration adding persistent pipeline schedules, durable scheduled execution jobs,
-- scheduler runtime health persistence, and scheduled trigger traceability on sync_runs (Task 11).

ALTER TABLE sync_runs
    DROP CONSTRAINT IF EXISTS sync_runs_trigger_type_check;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_sync_runs_trigger_type'
          AND conrelid = 'sync_runs'::regclass
    ) THEN
        ALTER TABLE sync_runs
            ADD CONSTRAINT ck_sync_runs_trigger_type
            CHECK (trigger_type IN ('manual', 'scheduled'));
    END IF;
END $$;

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS schedule_id UUID NULL,
    ADD COLUMN IF NOT EXISTS scheduled_job_id UUID NULL,
    ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS dispatch_delay_ms BIGINT NULL
        CHECK (dispatch_delay_ms IS NULL OR dispatch_delay_ms >= 0);

CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_runs_scheduled_job_id
    ON sync_runs (scheduled_job_id)
    WHERE scheduled_job_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_sync_runs_trigger_created
    ON sync_runs (trigger_type, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sync_runs_schedule_created
    ON sync_runs (schedule_id, created_at DESC, id DESC)
    WHERE schedule_id IS NOT NULL;

ALTER TABLE sync_execution_logs
    DROP CONSTRAINT IF EXISTS sync_execution_logs_phase_check;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_sync_execution_logs_phase'
          AND conrelid = 'sync_execution_logs'::regclass
    ) THEN
        ALTER TABLE sync_execution_logs
            ADD CONSTRAINT ck_sync_execution_logs_phase
            CHECK (
                phase IS NULL OR phase IN (
                    'plan',
                    'extract',
                    'transform',
                    'write',
                    'checkpoint',
                    'retry',
                    'recovery',
                    'cursor',
                    'lifecycle',
                    'schedule'
                )
            );
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS pipeline_schedules (
    id UUID PRIMARY KEY,
    pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE RESTRICT,
    schedule_type VARCHAR(16) NOT NULL CHECK (schedule_type IN ('interval', 'cron')),
    interval_value INTEGER NULL CHECK (interval_value IS NULL OR interval_value >= 1),
    interval_unit VARCHAR(16) NULL CHECK (
        interval_unit IS NULL OR interval_unit IN ('minutes', 'hours', 'days')
    ),
    cron_expression VARCHAR(128) NULL,
    timezone VARCHAR(100) NOT NULL DEFAULT 'UTC' CHECK (char_length(btrim(timezone)) > 0),
    is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    start_at TIMESTAMPTZ NULL,
    next_run_at TIMESTAMPTZ NULL,
    last_scheduled_at TIMESTAMPTZ NULL,
    last_dispatched_at TIMESTAMPTZ NULL,
    last_job_id UUID NULL,
    last_run_id UUID NULL REFERENCES sync_runs (id) ON DELETE SET NULL,
    last_job_status VARCHAR(24) NULL,
    overlap_policy VARCHAR(24) NOT NULL DEFAULT 'skip_if_running' CHECK (
        overlap_policy IN ('skip_if_running')
    ),
    misfire_policy VARCHAR(24) NOT NULL DEFAULT 'skip_missed' CHECK (
        misfire_policy IN ('skip_missed', 'run_once_if_missed')
    ),
    missed_occurrence_count BIGINT NOT NULL DEFAULT 0 CHECK (missed_occurrence_count >= 0),
    skipped_occurrence_count BIGINT NOT NULL DEFAULT 0 CHECK (skipped_occurrence_count >= 0),
    schedule_version INTEGER NOT NULL DEFAULT 1 CHECK (schedule_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_pipeline_schedules_pipeline UNIQUE (pipeline_id),
    CONSTRAINT ck_pipeline_schedules_definition CHECK (
        (
            schedule_type = 'interval'
            AND interval_value IS NOT NULL
            AND interval_unit IS NOT NULL
            AND cron_expression IS NULL
        )
        OR (
            schedule_type = 'cron'
            AND cron_expression IS NOT NULL
            AND char_length(btrim(cron_expression)) > 0
            AND interval_value IS NULL
            AND interval_unit IS NULL
        )
    )
);

CREATE INDEX IF NOT EXISTS ix_pipeline_schedules_due
    ON pipeline_schedules (next_run_at ASC)
    WHERE is_enabled = TRUE AND next_run_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_pipeline_schedules_updated
    ON pipeline_schedules (updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS scheduled_execution_jobs (
    id UUID PRIMARY KEY,
    schedule_id UUID NULL REFERENCES pipeline_schedules (id) ON DELETE SET NULL,
    pipeline_id UUID NOT NULL REFERENCES pipelines (id) ON DELETE RESTRICT,
    schedule_version INTEGER NOT NULL CHECK (schedule_version >= 1),
    scheduled_for TIMESTAMPTZ NOT NULL,
    occurrence_key VARCHAR(160) NOT NULL CHECK (char_length(btrim(occurrence_key)) > 0),
    job_status VARCHAR(24) NOT NULL CHECK (
        job_status IN ('pending', 'claimed', 'dispatched', 'skipped', 'failed', 'cancelled')
    ),
    sync_run_id UUID NULL REFERENCES sync_runs (id) ON DELETE SET NULL,
    claim_id UUID NULL,
    claim_expires_at TIMESTAMPTZ NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    reason_code VARCHAR(64) NULL,
    reason_message VARCHAR(500) NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    dispatched_at TIMESTAMPTZ NULL,
    completed_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_sched_jobs_occurrence_key UNIQUE (occurrence_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_sched_jobs_sync_run_id
    ON scheduled_execution_jobs (sync_run_id)
    WHERE sync_run_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sched_jobs_sched_occ
    ON scheduled_execution_jobs (schedule_id, scheduled_for)
    WHERE schedule_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_sched_jobs_pending_claim
    ON scheduled_execution_jobs (scheduled_for ASC, created_at ASC)
    WHERE job_status = 'pending';

CREATE INDEX IF NOT EXISTS ix_sched_jobs_expired_claims
    ON scheduled_execution_jobs (claim_expires_at ASC)
    WHERE job_status = 'claimed';

CREATE INDEX IF NOT EXISTS ix_sched_jobs_pipeline_history
    ON scheduled_execution_jobs (pipeline_id, scheduled_for DESC, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_sched_jobs_schedule_history
    ON scheduled_execution_jobs (schedule_id, scheduled_for DESC, id DESC)
    WHERE schedule_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS scheduler_runtime_state (
    singleton_id SMALLINT PRIMARY KEY CHECK (singleton_id = 1),
    worker_running BOOLEAN NOT NULL DEFAULT FALSE,
    last_poll_at TIMESTAMPTZ NULL,
    last_successful_poll_at TIMESTAMPTZ NULL,
    last_heartbeat_at TIMESTAMPTZ NULL,
    last_error_code VARCHAR(64) NULL,
    last_error_message VARCHAR(500) NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
