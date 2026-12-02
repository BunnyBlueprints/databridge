# Changelog

All notable changes to DataBridge are documented in this file.

## [0.1.0] - 2026-12-02

Initial open-source release (Stage 5 complete — Tasks 04–12).

### Added

- **Metadata Persistence & Migrations (`0001`–`0012`)**: Async PostgreSQL persistence (`psycopg` + `psycopg_pool`), AES-256-GCM encrypted connector credentials (`CREDENTIAL_ENCRYPTION_KEYS`), forward-only SQL migrations guarded by PostgreSQL session advisory locking (`842012001`), and `backup_metadata.sh` / `restore_metadata.sh` utilities.
- **Schema Discovery & Mapping Studio**: PostgreSQL, MongoDB, MySQL, REST API (SSRF-hardened), and transient CSV/JSON discovery and testing; deterministic field mappings, transform rules (`direct`, `constant`, `trim`, `lowercase`, `uppercase`, `cast`), and schema drift checks.
- **Synchronization Engine & Reliability**:
  - Live PostgreSQL and MongoDB full-load + incremental (`timestamp`, `monotonic_id`) extraction and writing (`insert_only`, `upsert`), with nullable-safe numeric/Decimal preservation and empty-dataset handling.
  - Durable per-batch checkpoints (`sync_checkpoints`), bounded exponential-backoff retry, cooperative cancellation, ambiguous-write intervention handling, and startup/manual crash recovery.
  - Background worker lease renewal and PostgreSQL lease-expiry fencing (`recovery_lease_expires_at >= NOW()`), plus `worker_instances` heartbeats and `owner_instance_id` run ownership tracking (migration `0012`).
- **Scheduling & Observability**:
  - Interval and Cron (`croniter`) schedules, misfire policies, atomic `FOR UPDATE SKIP LOCKED` dispatching, PostgreSQL advisory-locked global concurrency admission (`842011001`), structured sanitized execution logs (`sync_execution_logs`), and bounded log retention cleanup with dry-run preview.
- **Production Frontend & Deployment**:
  - Full React 19 + TypeScript + Vite SPA connected 100% to live backend APIs across Dashboard, Connections, Data Explorer, Mapping Studio, Pipelines, Schedules, Run Monitoring, Run Detail, and Settings & Diagnostics (including persisted light/dark theme toggle and 2-step schedule deletion confirmation).
  - Route-level `React.lazy()` code splitting reducing initial JS entry chunk from ~`823.61 kB` to `283.33 kB` (`90.06 kB` gzip).
  - Non-root `apps/api/Dockerfile`, unprivileged Nginx `apps/web/Dockerfile`, `docker-compose.yml`, GitHub Actions workflow (`.github/workflows/ci.yml`), and release benchmark/E2E scripts.

### Fixed

- Prevented `PostgresDestinationWriter.open_session()` from masking caller exceptions (`STALE_RECOVERY_CLAIM`, cancellation signals, metadata DB conflicts) as connection errors during single- or per-batch write sessions.
- Serialized `PipelineService.disable_pipeline()` and `archive_pipeline()` updates with schedule state under the global PostgreSQL transaction advisory lock.
- Removed frontend mock data modules, placeholder pages, and dead navigation links.
