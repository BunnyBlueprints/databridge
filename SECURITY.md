# Security Policy

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities, credential leaks, SSRF bypasses, or remote code execution risks.

Report suspected vulnerabilities privately to the repository maintainers by opening a GitHub Private Security Advisory on the repository (or contacting the maintainers out-of-band before public disclosure) with:

- Affected commit SHA, endpoint, or module
- Minimal reproduction steps or proof of concept
- Impact assessment and any suggested remediation

We will acknowledge reports within 3 business days and coordinate a fix before public disclosure.

## Security Boundaries in v0.1.0

1. **No Built-in Authentication / RBAC**: DataBridge v0.1.0 does not authenticate HTTP clients or enforce tenant authorization. Anyone who can reach the API can read/modify connections (masked secrets), mappings, pipelines, schedules, and trigger sync runs. Always bind to `127.0.0.1` or terminate behind an authenticating reverse proxy (OAuth2 Proxy, SSO, mTLS, or VPN).
2. **AES-256-GCM Credential Encryption**: Connector credentials stored in PostgreSQL are encrypted using `CREDENTIAL_ENCRYPTION_KEYS` and bound with `{connection_id}:{connector_type}:{key_version}` AAD. Secret keys are never stored in PostgreSQL and never returned in API responses or logs (`sanitize_error_message` redacts configured secret tokens).
3. **SSRF Protections on REST Testing**: HTTP/HTTPS connection tests validate resolved IP addresses via pinned `httpcore` sockets against loopback, link-local, RFC1918 private, and cloud metadata ranges, and disable redirects by default.
4. **TLS Support on Connectors**: Ensure production external database connections enable TLS/SSL (`sslmode=require` / TLS CA configuration) over untrusted networks.
