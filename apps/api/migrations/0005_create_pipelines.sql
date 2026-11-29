-- Forward-only migration creating persistent pipeline definitions referencing saved connections and mappings.
-- Uses qualified object keys (surviving schema snapshot rotation) and ON DELETE RESTRICT on connections/mappings.

CREATE TABLE IF NOT EXISTS pipelines (
    id UUID PRIMARY KEY,
    name VARCHAR(120) NOT NULL CHECK (char_length(btrim(name)) > 0),
    description TEXT NULL,
    source_connection_id UUID NOT NULL REFERENCES connections (id) ON DELETE RESTRICT,
    destination_connection_id UUID NOT NULL REFERENCES connections (id) ON DELETE RESTRICT,
    mapping_id UUID NOT NULL REFERENCES mappings (id) ON DELETE RESTRICT,
    source_object_key VARCHAR(512) NOT NULL CHECK (char_length(btrim(source_object_key)) > 0),
    destination_object_key VARCHAR(512) NOT NULL CHECK (
        char_length(btrim(destination_object_key)) > 0
    ),
    sync_mode VARCHAR(24) NOT NULL CHECK (sync_mode IN ('full', 'incremental')),
    sync_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(sync_config) = 'object'),
    write_strategy VARCHAR(32) NOT NULL CHECK (write_strategy IN ('insert_only', 'upsert')),
    write_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(write_config) = 'object'),
    status VARCHAR(24) NOT NULL DEFAULT 'draft' CHECK (
        status IN ('draft', 'ready', 'invalid', 'disabled', 'archived')
    ),
    is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    pipeline_version INTEGER NOT NULL DEFAULT 1 CHECK (pipeline_version >= 1),
    last_validated_mapping_version INTEGER NULL CHECK (
        last_validated_mapping_version IS NULL OR last_validated_mapping_version >= 1
    ),
    last_validated_source_fingerprint VARCHAR(64) NULL CHECK (
        last_validated_source_fingerprint IS NULL
        OR (
            char_length(last_validated_source_fingerprint) = 64
            AND last_validated_source_fingerprint ~ '^[0-9a-f]{64}$'
        )
    ),
    last_validated_destination_fingerprint VARCHAR(64) NULL CHECK (
        last_validated_destination_fingerprint IS NULL
        OR (
            char_length(last_validated_destination_fingerprint) = 64
            AND last_validated_destination_fingerprint ~ '^[0-9a-f]{64}$'
        )
    ),
    validation_summary JSONB NULL CHECK (
        validation_summary IS NULL OR jsonb_typeof(validation_summary) = 'object'
    ),
    archived_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_pipelines_enabled_status_consistency CHECK (
        (is_enabled = FALSE AND status IN ('disabled', 'archived'))
        OR (is_enabled = TRUE AND status IN ('draft', 'ready', 'invalid'))
    ),
    CONSTRAINT ck_pipelines_archived_timestamp CHECK (
        (status = 'archived' AND archived_at IS NOT NULL)
        OR (status <> 'archived' AND archived_at IS NULL)
    ),
    CONSTRAINT ck_pipelines_distinct_same_object CHECK (
        NOT (
            source_connection_id = destination_connection_id
            AND source_object_key = destination_object_key
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_pipelines_lower_name
    ON pipelines (LOWER(name));

CREATE INDEX IF NOT EXISTS ix_pipelines_source_connection
    ON pipelines (source_connection_id);

CREATE INDEX IF NOT EXISTS ix_pipelines_destination_connection
    ON pipelines (destination_connection_id);

CREATE INDEX IF NOT EXISTS ix_pipelines_mapping
    ON pipelines (mapping_id);

CREATE INDEX IF NOT EXISTS ix_pipelines_status
    ON pipelines (status);

CREATE INDEX IF NOT EXISTS ix_pipelines_enabled_status
    ON pipelines (is_enabled, status);

CREATE INDEX IF NOT EXISTS ix_pipelines_created_at_id
    ON pipelines (created_at DESC, id DESC);
