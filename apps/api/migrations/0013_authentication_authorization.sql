-- Forward-only migration adding application-level authentication, server-side sessions,
-- PostgreSQL-backed login rate limiting, durable security audit events, and actor attribution
-- on sync runs and pipeline schedules (Stage 6, Task 13).

CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY,
    email VARCHAR(320) NOT NULL,
    normalized_email VARCHAR(320) NOT NULL,
    display_name VARCHAR(120) NOT NULL,
    password_hash TEXT NOT NULL,
    role VARCHAR(24) NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'active',
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
    password_changed_at TIMESTAMPTZ NULL,
    last_login_at TIMESTAMPTZ NULL,
    disabled_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_users_normalized_email UNIQUE (normalized_email),
    CONSTRAINT ck_users_normalized_email CHECK (
        char_length(btrim(normalized_email)) > 0
        AND normalized_email = lower(btrim(normalized_email))
    ),
    CONSTRAINT ck_users_display_name CHECK (char_length(btrim(display_name)) > 0),
    CONSTRAINT ck_users_password_hash CHECK (char_length(password_hash) > 0),
    CONSTRAINT ck_users_role CHECK (role IN ('admin', 'operator', 'viewer')),
    CONSTRAINT ck_users_status CHECK (status IN ('active', 'disabled')),
    CONSTRAINT ck_users_disabled_at CHECK (
        (status = 'disabled' AND disabled_at IS NOT NULL)
        OR (status = 'active' AND disabled_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_users_role_status
    ON users (role, status);

CREATE INDEX IF NOT EXISTS ix_users_created_id
    ON users (created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    token_digest VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    idle_expires_at TIMESTAMPTZ NOT NULL,
    absolute_expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ NULL,
    revocation_reason VARCHAR(64) NULL,
    client_metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(client_metadata) = 'object'),
    CONSTRAINT uq_auth_sessions_token_digest UNIQUE (token_digest),
    CONSTRAINT ck_auth_sessions_expirations CHECK (idle_expires_at <= absolute_expires_at)
);

CREATE INDEX IF NOT EXISTS ix_auth_sessions_user_sessions
    ON auth_sessions (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_auth_sessions_active_lookup
    ON auth_sessions (token_digest, idle_expires_at, absolute_expires_at)
    WHERE revoked_at IS NULL;

CREATE INDEX IF NOT EXISTS ix_auth_sessions_expired_cleanup
    ON auth_sessions (absolute_expires_at, idle_expires_at, revoked_at);

CREATE TABLE IF NOT EXISTS auth_login_rate_limits (
    bucket_key VARCHAR(255) PRIMARY KEY,
    window_started_at TIMESTAMPTZ NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    blocked_until TIMESTAMPTZ NULL,
    audit_suppressed_count INTEGER NOT NULL DEFAULT 0 CHECK (audit_suppressed_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_auth_login_rate_limits_updated
    ON auth_login_rate_limits (updated_at);

CREATE TABLE IF NOT EXISTS security_audit_events (
    id UUID PRIMARY KEY,
    actor_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT,
    actor_email VARCHAR(320) NULL,
    actor_type VARCHAR(24) NOT NULL CHECK (actor_type IN ('user', 'system', 'cli', 'anonymous')),
    event_type VARCHAR(64) NOT NULL CHECK (char_length(btrim(event_type)) > 0),
    target_resource_type VARCHAR(64) NULL,
    target_resource_id VARCHAR(128) NULL,
    outcome VARCHAR(24) NOT NULL CHECK (outcome IN ('success', 'failure', 'denied')),
    context JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(context) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_security_audit_events_created
    ON security_audit_events (created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_security_audit_events_event_type_created
    ON security_audit_events (event_type, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS ix_security_audit_events_actor_created
    ON security_audit_events (actor_user_id, created_at DESC, id DESC)
    WHERE actor_user_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_security_audit_events_outcome_created
    ON security_audit_events (outcome, created_at DESC, id DESC);

ALTER TABLE sync_runs
    ADD COLUMN IF NOT EXISTS initiated_by_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS initiated_by_type VARCHAR(24) NOT NULL DEFAULT 'system'
        CHECK (initiated_by_type IN ('user', 'scheduler', 'system')),
    ADD COLUMN IF NOT EXISTS cancelled_by_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS recovered_by_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS recovered_by_type VARCHAR(24) NULL
        CHECK (recovered_by_type IS NULL OR recovered_by_type IN ('user', 'system'));

ALTER TABLE pipeline_schedules
    ADD COLUMN IF NOT EXISTS created_by_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT,
    ADD COLUMN IF NOT EXISTS updated_by_user_id UUID NULL REFERENCES users (id) ON DELETE RESTRICT;
