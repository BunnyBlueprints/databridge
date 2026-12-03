# DataBridge — Task 13: Authentication, Authorization & Access Control Architecture

**Stage / Task:** Stage 6, Task 13
**Status:** Completed (PostgreSQL 16 + FastAPI + React/Vite/Tailwind + Playwright verified)
**Migrations:** `0013_authentication_authorization.sql` (`users`, `auth_sessions`, `auth_login_rate_limits`, `security_audit_events`, and actor attribution on `sync_runs` & `pipeline_schedules`)

---

## Persistent Implementation Checklist

- [x] **Model & Architecture**: Single-organization, multi-user self-hosted authentication model (`admin`, `operator`, `viewer` roles). Explicitly **not** SaaS multi-tenancy or workspace resource isolation.
- [x] **Password Security**: Argon2id (`argon2-cffi`, `m=65536, t=3, p=4`), min 12 / max 128 characters (configurable up to 1024), long passphrases accepted, control characters rejected, zero silent truncation, dummy timing guard on unknown email lookups.
- [x] **Session Architecture**: 256-bit CSPRNG opaque session tokens (`secrets.token_urlsafe(32)`) sent only via `HttpOnly` cookie (`databridge_session`); only SHA-256 hex digests stored in PostgreSQL `auth_sessions`. Server-side idle timeout (`1800s` default) and absolute lifetime (`43200s` default).
- [x] **Cookies & Transport Security**: `Secure=true` enforced in production (`APP_ENV=production` rejects `AUTH_COOKIE_SECURE=false` and non-HTTPS non-localhost origins); `SameSite=lax`, host-only path `/`, zero `localStorage`/`sessionStorage`/`indexedDB` usage, zero URL credentials, zero JWTs.
- [x] **CSRF & Origin Protection**: Double-submit cookie (`databridge_csrf`) + `X-CSRF-Token` header checked with `hmac.compare_digest` + trusted `Origin`/`Referer` validation on all unsafe HTTP methods (`POST`, `PUT`, `PATCH`, `DELETE`), including `POST /api/v1/auth/login` and `POST /api/v1/auth/logout`.
- [x] **CLI Initial Admin Bootstrap**: `python -m app.cli.users create-admin` (interactive hidden prompt via `getpass` or `--password-stdin`) and `status`; duplicate email protection; fail-closed `initialized: false` state until an active admin exists; zero default passwords or public admin registration endpoint.
- [x] **Rate Limiting & Proxy Hygiene**: PostgreSQL-backed sliding/fixed window rate limits (`auth_login_rate_limits`) on normalized email + source IP and IP-wide buckets; `X-Forwarded-For` / `X-Real-IP` ignored unless `AUTH_TRUST_PROXY_HEADERS=true` AND peer IP is inside `AUTH_TRUSTED_PROXY_CIDRS`.
- [x] **Centralized RBAC & Last-Admin Protection**: Explicit permissions in `apps/api/src/app/core/authz.py`, enforced server-side on every protected `/api/v1/*` route via `require_permission(...)`; concurrent `pg_advisory_xact_lock` + `SELECT ... FOR UPDATE` prevents removing, demoting, or disabling the last active administrator.
- [x] **Security Audit Events & Background Decoupling**: Durable `security_audit_events` table (preserved across account disablement) with sanitized bounded JSON context; manual/scheduled/recovery actor attribution on `sync_runs` and `pipeline_schedules`; background scheduler and crash recovery continue running cleanly with zero active user sessions.
- [x] **Frontend Auth & Admin UI**: Login, Initialization Required guidance, Forced/Voluntary Change Password, Access Denied, User Administration (`/admin/users`), Security Audit Trail (`/admin/audit`), permission-aware navigation & controls across all operational pages.
- [x] **Testing & E2E**: 310 backend tests (including live PostgreSQL 16 + MongoDB 8 suites + backup/restore session invalidation), 37 frontend unit tests, and Playwright E2E (`scripts/run_task13_e2e.sh`).

---

## 1. Organizational Model Boundary

DataBridge implements **single-organization, multi-user role-based access control**:
- Users belong to one self-hosted DataBridge deployment and share access to organization resources according to their assigned role (`admin`, `operator`, `viewer`).
- DataBridge does **not** implement SaaS multi-tenant workspaces, organization IDs, or per-user ownership partitioning over connections, schemas, mappings, pipelines, or schedules.

---

## 2. Database Schema (`0013_authentication_authorization.sql`)

| Table | Purpose | Key Security Invariants |
| --- | --- | --- |
| `users` | Account identity, Argon2id `password_hash`, `role` (`admin\|operator\|viewer`), `status` (`active\|disabled`), `must_change_password`, lifecycle timestamps | Unique index on `normalized_email`; disabling is non-destructive (`disabled_at`) so historical audit and execution attribution stay valid (`ON DELETE RESTRICT`). |
| `auth_sessions` | Server-side sessions with `token_digest` (64-char SHA-256 hex), `idle_expires_at`, `absolute_expires_at`, `revoked_at`, bounded `client_metadata` | Raw session tokens are **never** stored in PostgreSQL; indexed for token lookup (`uq_auth_sessions_token_digest`), user lookup, active lookup, and cleanup. |
| `auth_login_rate_limits` | Shared multi-worker login attempt counters and bounded `blocked_until` timestamps | Prevents permanent attacker lockout; stale buckets pruned automatically in bounded batches. |
| `security_audit_events` | Immutable security/admin event history (`event_type`, `actor_user_id`, `actor_email`, `actor_type`, `target_resource_type`, `target_resource_id`, `outcome`, sanitized `context`, `created_at`) | Never stores plaintext passwords, tokens, hashes, decrypted credentials, or raw request bodies. |
| `sync_runs` / `pipeline_schedules` | Added `initiated_by_user_id`, `initiated_by_type`, `cancelled_by_user_id`, `recovered_by_user_id`, `recovered_by_type`, `created_by_user_id`, `updated_by_user_id` | Background scheduler sets `initiated_by_type='scheduler'` and crash recovery sets `recovered_by_type='system'` (`user_id=NULL`), decoupling automation from human login sessions. |

---

## 3. Initial Administrator Bootstrap

When no active `admin` exists, `GET /api/v1/auth/status` returns `{"initialized": false, "authenticated": false}` and `/login` shows provisioning guidance without allowing browser-based admin creation:

```bash
cd apps/api
uv run python -m app.cli.users create-admin
# Prompts for email, display name, hidden password, and confirmation via getpass.

# Non-interactive automation (avoid shell history exposure of passwords):
printf '%s\n' "$INITIAL_ADMIN_PASSWORD" | uv run python -m app.cli.users create-admin \
  --email "admin@example.com" \
  --display-name "Site Administrator" \
  --password-stdin

# Inspect initialization state:
uv run python -m app.cli.users status
```

---

## 4. Complete Route-to-Permission Matrix

### Public & Authentication Routes (`/health*`, `/api/v1/auth/*`)

| Method & Route | Access / Permission | Notes |
| --- | --- | --- |
| `GET /health`, `GET /health/db` | Public | Safe service/pool health check only; zero secrets or DSNs exposed. |
| `GET /api/v1/auth/status`, `GET /api/v1/auth/csrf` | Public | Sets CSRF cookie and reports `initialized` / `authenticated` booleans. |
| `POST /api/v1/auth/login` | Public + CSRF & Origin check | Rate-limited Argon2id check, generic failure message, session + CSRF token rotation, HttpOnly cookie issuance. |
| `POST /api/v1/auth/logout` | Authenticated (even if `mustChangePassword=true`) + CSRF | Revokes session digest in PostgreSQL and clears session cookie. |
| `GET /api/v1/auth/me` | Authenticated (even if `mustChangePassword=true`) | Returns user summary, sorted explicit `permissions`, active session info, and CSRF token. |
| `POST /api/v1/auth/change-password` | `auth:change_own_password` (even if `mustChangePassword=true`) + CSRF | Verifies current password, updates hash, clears `mustChangePassword`, revokes all other user sessions, issues fresh rotated session cookie. |

### Protected Domain & Administrative Routes (`/api/v1/*`)

*(All routes below reject missing/expired/disabled sessions with `401`, block `mustChangePassword=true` users with `403 PASSWORD_CHANGE_REQUIRED`, enforce CSRF + Origin checks on unsafe methods, and return `403 FORBIDDEN` when the caller's role lacks the required permission.)*

| Permission | Allowed Roles | Protected Endpoints |
| --- | --- | --- |
| `users:manage` | `admin` | `GET /api/v1/users`, `POST /api/v1/users`, `GET /api/v1/users/{user_id}`, `PATCH /api/v1/users/{user_id}`, `POST /api/v1/users/{user_id}/disable`, `POST /api/v1/users/{user_id}/enable`, `POST /api/v1/users/{user_id}/reset-password`, `POST /api/v1/users/{user_id}/revoke-sessions` |
| `security_audit:read` | `admin` | `GET /api/v1/security/audit-events` |
| `connections:read` | `admin`, `operator`, `viewer` | `GET /api/v1/connections`, `GET /api/v1/connections/{connection_id}` |
| `connections:manage` | `admin` | `POST /api/v1/connections/test`, `POST /api/v1/connections`, `PUT /api/v1/connections/{connection_id}`, `DELETE /api/v1/connections/{connection_id}`, `POST /api/v1/connections/{connection_id}/test` |
| `schemas:read` | `admin`, `operator`, `viewer` | `GET /api/v1/connections/{connection_id}/schema`, `GET /api/v1/connections/{connection_id}/objects`, `GET /api/v1/connections/{connection_id}/objects/{object_id}/fields` |
| `schemas:discover` | `admin`, `operator` | `POST /api/v1/connections/{connection_id}/discover` |
| `mappings:read` | `admin`, `operator`, `viewer` | `GET /api/v1/mappings`, `GET /api/v1/mappings/{mapping_id}` |
| `mappings:write` | `admin`, `operator` | `POST /api/v1/mappings`, `POST /api/v1/mappings/validate`, `PUT /api/v1/mappings/{mapping_id}`, `POST /api/v1/mappings/{mapping_id}/validate`, `DELETE /api/v1/mappings/{mapping_id}` |
| `pipelines:read` | `admin`, `operator`, `viewer` | `GET /api/v1/pipelines/capabilities`, `GET /api/v1/pipelines`, `GET /api/v1/pipelines/{pipeline_id}` |
| `pipelines:write` | `admin`, `operator` | `POST /api/v1/pipelines`, `PUT /api/v1/pipelines/{pipeline_id}`, `POST /api/v1/pipelines/{pipeline_id}/validate`, `POST /api/v1/pipelines/{pipeline_id}/enable`, `POST /api/v1/pipelines/{pipeline_id}/disable`, `POST /api/v1/pipelines/{pipeline_id}/archive`, `DELETE /api/v1/pipelines/{pipeline_id}` |
| `cursors:reset` | `admin` | `POST /api/v1/pipelines/{pipeline_id}/cursor/reset` |
| `runs:read` | `admin`, `operator`, `viewer` | `GET /api/v1/runs/transforms`, `GET /api/v1/pipelines/{pipeline_id}/cursor`, `GET /api/v1/pipelines/{pipeline_id}/runs`, `GET /api/v1/runs/{run_id}`, `GET /api/v1/runs/{run_id}/checkpoints`, `GET /api/v1/runs/{run_id}/reliability` |
| `runs:execute` | `admin`, `operator` | `POST /api/v1/pipelines/{pipeline_id}/runs` |
| `runs:cancel` | `admin`, `operator` | `POST /api/v1/runs/{run_id}/cancel` |
| `runs:recover` | `admin` | `POST /api/v1/runs/{run_id}/recover` |
| `monitoring:read` | `admin`, `operator`, `viewer` | `GET /api/v1/runs`, `GET /api/v1/runs/{run_id}/detail`, `GET /api/v1/runs/{run_id}/logs`, `GET /api/v1/runs/{run_id}/metrics`, `GET /api/v1/pipelines/{pipeline_id}/metrics`, `GET /api/v1/monitoring/metrics` |
| `monitoring:retention` | `admin` | `POST /api/v1/monitoring/logs/retention` |
| `schedules:read` | `admin`, `operator`, `viewer` | `GET /api/v1/pipelines/{pipeline_id}/schedule`, `GET /api/v1/pipelines/{pipeline_id}/schedule/history`, `GET /api/v1/schedules`, `GET /api/v1/scheduler/jobs`, `GET /api/v1/scheduler/status` |
| `schedules:write` | `admin`, `operator` | `POST /api/v1/schedules/preview`, `POST/PUT /api/v1/pipelines/{pipeline_id}/schedule`, `POST /api/v1/pipelines/{pipeline_id}/schedule/enable`, `POST /api/v1/pipelines/{pipeline_id}/schedule/disable`, `DELETE /api/v1/pipelines/{pipeline_id}/schedule` |

---

## 5. Security Audit Classification (Transactional vs Best-Effort)

- **Transactional Audit Events** (committed atomically with the database mutation in PostgreSQL):
  - `auth.admin_bootstrap`, `user.created`, `user.updated`, `user.role_changed`, `user.disabled`, `user.enabled`, `user.password_reset`, `user.sessions_revoked`, `auth.password_changed`
- **Best-Effort Audit Events** (persisted safely in separate bounded DB call so audit logging outages or failure storms never mask the primary response or cause recursive failures):
  - `auth.login.success`, `auth.login.failure`, `auth.login.rate_limited`, `auth.logout`, `authz.denied`
  - Domain mutations: `connection.created/updated/deleted/tested`, `pipeline.run_requested`, `pipeline.cursor_reset`, `run.cancelled`, `run.recovered`, `schedule.*`, `monitoring.retention_cleanup`

---

## 6. Backup & Restore Security Behavior

- `scripts/backup_metadata.sh` exports PostgreSQL metadata tables including `users`, `security_audit_events`, and domain metadata (still excluding `CREDENTIAL_ENCRYPTION_KEYS`).
- `scripts/restore_metadata.sh --yes-restore` automatically runs `DELETE FROM auth_sessions;` after restore so stale session tokens backed up before a restore event cannot survive or grant unauthorized access in the restored instance. Existing `users` remain preserved and administrators can log back in immediately.
