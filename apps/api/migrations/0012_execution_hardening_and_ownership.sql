-- Forward-only migration adding worker instance heartbeats, run ownership tagging,
-- and execution hardening indexes for Stage 5 Task 12 release readiness.

CREATE TABLE IF NOT EXISTS worker_instances (
    instance_id UUID PRIMARY KEY,
    host_label VARCHAR(255) NOT NULL DEFAULT '',
    status VARCHAR(24) NOT NULL CHECK (status IN ('active', 'stopped')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_worker_instances_active_lease
    ON worker_instances (status, lease_expires_at);

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS owner_instance_id UUID NULL;

CREATE INDEX IF NOT EXISTS ix_sync_runs_owner_instance
    ON sync_runs (owner_instance_id)
    WHERE status IN ('pending', 'running', 'retrying', 'recovering');
