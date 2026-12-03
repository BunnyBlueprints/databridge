# Security Policy

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities, credential leaks, SSRF bypasses, or remote code execution risks.

Report suspected vulnerabilities privately to the repository maintainers by opening a GitHub Private Security Advisory on the repository (or contacting the maintainers out-of-band before public disclosure) with:

- Affected commit SHA, endpoint, or module
- Minimal reproduction steps or proof of concept
- Impact assessment and any suggested remediation

We will acknowledge reports within 3 business days and coordinate a fix before public disclosure.

## Security Boundaries

1. **Application Authentication, Sessions & RBAC**: DataBridge enforces server-side session authentication across all operational API routes (`/api/v1/*` except `/api/v1/auth/status`, `/api/v1/auth/csrf`, and `/api/v1/auth/login`). Passwords are hashed with Argon2id, opaque session tokens are stored solely as SHA-256 digests in PostgreSQL, cookies are `HttpOnly` with `SameSite=Lax` (and mandatory `Secure=true` in `APP_ENV=production`), state-changing requests enforce CSRF token + trusted Origin checks, and permissions are strictly enforced across `admin`, `operator`, and `viewer` roles. This is a single-organization multi-user RBAC model (not multi-tenant SaaS isolation).
2. **Initial Administrator Bootstrap**: No default admin username/password is shipped. Provision the initial admin exclusively from the CLI (`python -m app.cli.users create-admin`).
3. **AES-256-GCM Credential Encryption**: Connector credentials stored in PostgreSQL are encrypted using `CREDENTIAL_ENCRYPTION_KEYS` and bound with `{connection_id}:{connector_type}:{key_version}` AAD. Secret keys are never stored in PostgreSQL and never returned in API responses or logs (`sanitize_error_message` redacts configured secret tokens).
4. **SSRF Protections on REST Testing**: HTTP/HTTPS connection tests validate resolved IP addresses via pinned `httpcore` sockets against loopback, link-local, RFC1918 private, and cloud metadata ranges, and disable redirects by default.
5. **TLS Support on Connectors & Production Deployments**: Serve the UI/API behind HTTPS TLS termination in production (`APP_ENV=production` rejects non-HTTPS origins or `AUTH_COOKIE_SECURE=false`), and configure `sslmode=require` / TLS on external connector targets over untrusted networks.
