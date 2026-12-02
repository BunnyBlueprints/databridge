-- Forward-only migration adding worker instance lease ownership columns to
-- scheduled_execution_jobs and scheduler_runtime_state for Task 11 hardening.

ALTER TABLE scheduled_execution_jobs
    ADD COLUMN IF NOT EXISTS claimed_by_instance_id UUID NULL;

CREATE INDEX IF NOT EXISTS ix_sched_jobs_claimed_instance
    ON scheduled_execution_jobs (claimed_by_instance_id)
    WHERE job_status = 'claimed';

ALTER TABLE scheduler_runtime_state
    ADD COLUMN IF NOT EXISTS owner_instance_id UUID NULL,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ NULL;
