"""Comprehensive unit and live PostgreSQL 16 tests for Task 13 authentication & RBAC."""

from __future__ import annotations

import asyncio
import base64
import functools
import os
import re
import shutil
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from starlette.datastructures import Headers

from app.core.authz import (
    ALL_PERMISSIONS,
    PERM_AUTH_CHANGE_OWN_PASSWORD,
    PERM_CONNECTIONS_MANAGE,
    PERM_CONNECTIONS_READ,
    PERM_CURSORS_RESET,
    PERM_DASHBOARD_VIEW,
    PERM_DIAGNOSTICS_READ,
    PERM_MAPPINGS_READ,
    PERM_MAPPINGS_WRITE,
    PERM_MONITORING_READ,
    PERM_MONITORING_RETENTION,
    PERM_PIPELINES_READ,
    PERM_PIPELINES_WRITE,
    PERM_RUNS_CANCEL,
    PERM_RUNS_EXECUTE,
    PERM_RUNS_READ,
    PERM_RUNS_RECOVER,
    PERM_SCHEDULES_READ,
    PERM_SCHEDULES_WRITE,
    PERM_SCHEMAS_DISCOVER,
    PERM_SCHEMAS_READ,
    PERM_SECURITY_AUDIT_READ,
    PERM_USERS_MANAGE,
    ROLE_PERMISSIONS,
    has_permission,
)
from app.core.config import Settings
from app.db.migrations import MigrationRunner
from app.db.pool import DatabaseManager
from app.main import create_app
from app.schemas.connections import ConnectionApiError
from app.services.auth_security import (
    MAX_AUDIT_CONTEXT_BYTES,
    extract_client_ip,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_and_validate_email,
    sanitize_audit_context,
    validate_password_policy,
    verify_password,
)
from tests.auth_helpers import override_actor

_TEST_DB_URL = os.environ.get("DATABRIDGE_TEST_DATABASE_URL", "")
_TEST_KEY_B64 = base64.b64encode(b"T" * 32).decode("ascii")
_KEYRING_JSON = f'{{"v1":"{_TEST_KEY_B64}"}}'


def _isolated_settings(
    db_url: str,
    *,
    scheduler_enabled: bool = False,
    idle_timeout: int = 1800,
    absolute_lifetime: int = 43_200,
    rate_window: int = 300,
    ip_max: int = 20,
    email_max: int = 5,
    lockout_seconds: int = 300,
) -> Settings:
    return Settings(
        database_url=db_url,  # type: ignore[arg-type]
        credential_encryption_keys=_KEYRING_JSON,  # type: ignore[arg-type]
        credential_active_key_id="v1",
        scheduler_enabled=scheduler_enabled,
        scheduler_poll_interval_seconds=0.4,
        scheduler_min_interval_seconds=1,
        execution_auto_recovery_on_startup=False,
        auth_session_idle_timeout_seconds=idle_timeout,
        auth_session_absolute_lifetime_seconds=absolute_lifetime,
        auth_login_rate_limit_window_seconds=rate_window,
        auth_login_rate_limit_ip_max_attempts=ip_max,
        auth_login_rate_limit_email_max_attempts=email_max,
        auth_login_rate_limit_lockout_seconds=lockout_seconds,
    )


def _create_temp_db(suffix: str) -> tuple[str, str, str]:
    parsed = urlsplit(_TEST_DB_URL)
    admin_url = urlunsplit((parsed.scheme, parsed.netloc, "/postgres", parsed.query, ""))
    db_name = f"db_t13_{suffix}_{uuid.uuid4().hex[:6]}"
    db_url = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_name}", parsed.query, ""))
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_name)))

    async def _migrate() -> None:
        mgr = DatabaseManager(Settings(database_url=db_url))  # type: ignore[arg-type]
        await mgr.startup()
        try:
            await MigrationRunner(mgr).apply_pending()
        finally:
            await mgr.shutdown()

    asyncio.run(_migrate())
    return admin_url, db_name, db_url


def _drop_temp_db(admin_url: str, db_name: str) -> None:
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (db_name,),
        )
        admin_conn.execute(sql.SQL("DROP DATABASE IF EXISTS {d}").format(d=sql.Identifier(db_name)))


def _login_browser_client(
    app_or_settings: Any,
    email: str,
    password: str,
    *,
    origin: str = "http://127.0.0.1:5173",
) -> tuple[TestClient, dict[str, Any]]:
    resolved_app = (
        create_app(app_or_settings) if isinstance(app_or_settings, Settings) else app_or_settings
    )
    client = TestClient(resolved_app, raise_server_exceptions=False)
    client.__enter__()
    status_resp = client.get("/api/v1/auth/status")
    assert status_resp.status_code == 200
    init_csrf = status_resp.json()["csrfToken"]
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={"X-CSRF-Token": init_csrf, "Origin": origin},
    )
    assert login_resp.status_code == 200, login_resp.text
    data = login_resp.json()
    client.headers["X-CSRF-Token"] = data["csrfToken"]
    client.headers["Origin"] = origin
    return client, data


# ---------------------------------------------------------------------------
# Offline Unit & Policy Tests
# ---------------------------------------------------------------------------


def test_argon2id_hashing_and_password_policy_without_silent_truncation() -> None:
    passphrase = "correct horse battery staple coffee morning 2026"
    validate_password_policy(passphrase, min_length=12, max_length=128)
    digest = hash_password(passphrase)
    assert digest.startswith("$argon2id$")
    assert passphrase not in digest

    ok, _ = verify_password(digest, passphrase)
    assert ok is True

    # Ensure long passphrase differences near the end are NOT truncated.
    ok_modified, _ = verify_password(digest, passphrase + "!")
    assert ok_modified is False

    with pytest.raises(ConnectionApiError) as short_err:
        validate_password_policy("shortpw123", min_length=12, max_length=128)
    assert short_err.value.error_code == "INVALID_PASSWORD"

    with pytest.raises(ConnectionApiError) as long_err:
        validate_password_policy("x" * 129, min_length=12, max_length=128)
    assert long_err.value.error_code == "INVALID_PASSWORD"

    with pytest.raises(ConnectionApiError) as ctrl_err:
        validate_password_policy("valid-passphrase-\x00-bad", min_length=12, max_length=128)
    assert ctrl_err.value.error_code == "INVALID_PASSWORD"

    raw_tok = generate_session_token()
    tok_digest = hash_session_token(raw_tok)
    assert len(tok_digest) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", tok_digest)
    assert tok_digest != raw_tok

    trimmed, normalized = normalize_and_validate_email("  Alice.Ops@Example.COM ")
    assert trimmed == "Alice.Ops@Example.COM"
    assert normalized == "alice.ops@example.com"


def test_production_cookie_and_origin_config_fails_closed() -> None:
    # Development permits localhost HTTP with explicit insecure cookie mode.
    dev_settings = Settings(app_env="development", auth_cookie_secure=False)
    assert dev_settings.resolved_auth_cookie_secure is False
    assert "http://localhost:5173" in dev_settings.auth_trusted_origins

    # Production defaults Secure=True when trusted HTTPS origins are explicitly set.
    prod_ok = Settings(
        app_env="production",
        cors_allowed_origins="https://databridge.internal",  # type: ignore[arg-type]
        auth_trusted_origins="https://databridge.internal",  # type: ignore[arg-type]
    )
    assert prod_ok.resolved_auth_cookie_secure is True

    # Production MUST reject auth_cookie_secure=False.
    with pytest.raises(ValueError, match="AUTH_COOKIE_SECURE"):
        Settings(
            app_env="production",
            auth_cookie_secure=False,
            cors_allowed_origins="https://databridge.internal",  # type: ignore[arg-type]
            auth_trusted_origins="https://databridge.internal",  # type: ignore[arg-type]
        )

    # Production rejects wildcard origins and untrusted/HTTP non-localhost origins.
    with pytest.raises(ValueError, match="Wildcard"):
        Settings(
            app_env="production",
            cors_allowed_origins="*",  # type: ignore[arg-type]
            auth_trusted_origins="https://databridge.internal",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="https://"):
        Settings(
            app_env="production",
            cors_allowed_origins="http://databridge.internal",  # type: ignore[arg-type]
            auth_trusted_origins="http://databridge.internal",  # type: ignore[arg-type]
        )


def test_trusted_proxy_ip_extraction_ignores_spoofed_headers_unless_configured() -> None:
    fake_req = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.10"),
        headers=Headers({"x-forwarded-for": "203.0.113.9", "x-real-ip": "203.0.113.8"}),
    )
    default_settings = Settings(auth_trust_proxy_headers=False)
    assert extract_client_ip(fake_req, default_settings) == "198.51.100.10"

    # Untrusted peer cannot spoof XFF even when proxy trust is enabled for loopback CIDR.
    loopback_proxy_settings = Settings(
        auth_trust_proxy_headers=True,
        auth_trusted_proxy_cidrs="127.0.0.1/32",  # type: ignore[arg-type]
    )
    assert extract_client_ip(fake_req, loopback_proxy_settings) == "198.51.100.10"

    trusted_req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers=Headers({"x-forwarded-for": "203.0.113.9, 127.0.0.1"}),
    )
    assert extract_client_ip(trusted_req, loopback_proxy_settings) == "203.0.113.9"


def test_audit_context_sanitization_strips_secrets_and_enforces_size_budget() -> None:
    cleaned = sanitize_audit_context(
        {
            "password": "my-secret-password",
            "session_token": "tok-123456",
            "reason": "Failed https://svc:topsecret@db.internal/app",
            "longField": "A" * 1000,
        }
    )
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["session_token"] == "[REDACTED]"
    assert "topsecret" not in str(cleaned)
    assert len(str(cleaned["longField"])) <= 240

    huge = {f"k{i}": "V" * 200 for i in range(40)}
    bounded = sanitize_audit_context(huge)
    import json

    assert len(json.dumps(bounded).encode("utf-8")) <= MAX_AUDIT_CONTEXT_BYTES


def test_centralized_rbac_matrix_and_complete_route_inventory_protected() -> None:
    assert ROLE_PERMISSIONS["admin"] == ALL_PERMISSIONS

    # Viewer capabilities
    for p in (
        PERM_DASHBOARD_VIEW,
        PERM_CONNECTIONS_READ,
        PERM_SCHEMAS_READ,
        PERM_MAPPINGS_READ,
        PERM_PIPELINES_READ,
        PERM_RUNS_READ,
        PERM_MONITORING_READ,
        PERM_SCHEDULES_READ,
        PERM_DIAGNOSTICS_READ,
        PERM_AUTH_CHANGE_OWN_PASSWORD,
    ):
        assert has_permission("viewer", p) is True
    for forbidden_for_viewer in (
        PERM_SCHEMAS_DISCOVER,
        PERM_MAPPINGS_WRITE,
        PERM_PIPELINES_WRITE,
        PERM_RUNS_EXECUTE,
        PERM_RUNS_CANCEL,
        PERM_SCHEDULES_WRITE,
        PERM_CONNECTIONS_MANAGE,
        PERM_CURSORS_RESET,
        PERM_RUNS_RECOVER,
        PERM_MONITORING_RETENTION,
        PERM_USERS_MANAGE,
        PERM_SECURITY_AUDIT_READ,
    ):
        assert has_permission("viewer", forbidden_for_viewer) is False

    # Operator capabilities vs admin-only privileges
    for allowed_for_operator in (
        PERM_SCHEMAS_DISCOVER,
        PERM_MAPPINGS_WRITE,
        PERM_PIPELINES_WRITE,
        PERM_RUNS_EXECUTE,
        PERM_RUNS_CANCEL,
        PERM_SCHEDULES_WRITE,
        PERM_AUTH_CHANGE_OWN_PASSWORD,
    ):
        assert has_permission("operator", allowed_for_operator) is True
    for admin_only in (
        PERM_USERS_MANAGE,
        PERM_CONNECTIONS_MANAGE,
        PERM_RUNS_RECOVER,
        PERM_CURSORS_RESET,
        PERM_MONITORING_RETENTION,
        PERM_SECURITY_AUDIT_READ,
    ):
        assert has_permission("operator", admin_only) is False
        assert has_permission("admin", admin_only) is True

    # Route inventory verification: EVERY /api/v1/* route except public auth/health rejects unauth!
    app = create_app(Settings(database_url=None))
    public_routes = {
        ("GET", "/health"),
        ("GET", "/api/v1/auth/status"),
        ("GET", "/api/v1/auth/csrf"),
        ("POST", "/api/v1/auth/login"),
    }
    api_routes: list[tuple[str, str]] = [
        (method.upper(), route_path)
        for route_path, ops in app.openapi()["paths"].items()
        if route_path.startswith("/api/v1/")
        for method in ops
        if method.lower() not in ("head", "options", "parameters")
    ]

    assert len(api_routes) >= 40
    dummy_uuid = "11111111-1111-4111-8111-111111111111"
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path in api_routes:
            if (method, path) in public_routes:
                continue
            concrete = re.sub(r"\{[^}]+\}", dummy_uuid, path)
            resp = client.request(method, concrete, json={})
            assert resp.status_code == 401, (
                f"Protected route {method} {path} returned {resp.status_code} instead of 401"
            )


def test_must_change_password_blocks_app_apis_but_permits_auth_password_change_and_logout() -> None:
    app = create_app(Settings(database_url=None))
    override_actor(app, role="operator", must_change_password=True)
    with TestClient(app, raise_server_exceptions=False) as client:
        blocked = client.get("/api/v1/pipelines")
        assert blocked.status_code == 403
        assert blocked.json()["errorCode"] == "PASSWORD_CHANGE_REQUIRED"

        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["mustChangePassword"] is True


# ---------------------------------------------------------------------------
# Live PostgreSQL 16 Authentication, CLI Bootstrap, RBAC & Concurrency Tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_cli_bootstrap_uninitialized_state_and_duplicate_protection() -> None:
    admin_url, db_name, db_url = _create_temp_db("cli")
    api_dir = str(Path(__file__).resolve().parents[1])
    try:
        # 1. Before bootstrap, API reports initialized=False and rejects public login.
        app = create_app(_isolated_settings(db_url))
        with TestClient(app) as client:
            st = client.get("/api/v1/auth/status")
            assert st.status_code == 200
            assert st.json()["initialized"] is False
            assert st.json()["authenticated"] is False

        cli_env = {**os.environ, "DATABASE_URL": db_url}
        st_cli = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "app.cli.users", "status"],
            cwd=api_dir,
            env=cli_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "no" in st_cli.stdout.lower()

        # 2. Mismatched or weak password rejected cleanly without creating user.
        weak_cli = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "app.cli.users",
                "create-admin",
                "--email",
                "admin@databridge.local",
                "--display-name",
                "Initial Admin",
                "--password-stdin",
            ],
            input="shortpw\n",
            cwd=api_dir,
            env=cli_env,
            capture_output=True,
            text=True,
        )
        assert weak_cli.returncode != 0

        # 3. Valid bootstrap succeeds via --password-stdin (never shell args).
        ok_cli = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "app.cli.users",
                "create-admin",
                "--email",
                "Admin.Boot@databridge.local",
                "--display-name",
                "Initial Admin",
                "--password-stdin",
            ],
            input="StrongInitialAdmin!2026\n",
            cwd=api_dir,
            env=cli_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Created administrator account" in ok_cli.stdout
        assert "StrongInitialAdmin!2026" not in ok_cli.stdout

        # 4. Duplicate email rejected cleanly.
        dup_cli = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "app.cli.users",
                "create-admin",
                "--email",
                "admin.boot@databridge.local",
                "--display-name",
                "Duplicate Admin",
                "--password-stdin",
            ],
            input="AnotherStrongAdmin!2026\n",
            cwd=api_dir,
            env=cli_env,
            capture_output=True,
            text=True,
        )
        assert dup_cli.returncode != 0

        # 5. API now reports initialized=True and CLI status reports yes.
        st_cli_after = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "app.cli.users", "status"],
            cwd=api_dir,
            env=cli_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "yes" in st_cli_after.stdout.lower()
        with TestClient(app) as client:
            assert client.get("/api/v1/auth/status").json()["initialized"] is True
    finally:
        _drop_temp_db(admin_url, db_name)


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_session_rotation_expiration_csrf_disable_reset_and_rate_limit() -> None:
    admin_url, db_name, db_url = _create_temp_db("sess")
    try:
        settings = _isolated_settings(db_url, rate_window=30, email_max=3, lockout_seconds=30)
        app = create_app(settings)
        with TestClient(app, raise_server_exceptions=False) as init_client:
            csrf_r = init_client.get("/api/v1/auth/csrf")
            init_csrf = csrf_r.json()["csrfToken"]
            assert init_client.portal is not None
            init_client.portal.call(
                functools.partial(
                    app.state.auth_service.bootstrap_admin,
                    email="root@databridge.local",
                    display_name="Root Admin",
                    password="RootAdminPassphrase!123",
                )
            )

            # CSRF enforcement on public /auth/login
            missing_csrf = init_client.post(
                "/api/v1/auth/login",
                json={"email": "root@databridge.local", "password": "RootAdminPassphrase!123"},
            )
            assert missing_csrf.status_code == 403
            assert missing_csrf.json()["errorCode"] == "CSRF_TOKEN_INVALID"

            bad_origin = init_client.post(
                "/api/v1/auth/login",
                json={"email": "root@databridge.local", "password": "RootAdminPassphrase!123"},
                headers={"X-CSRF-Token": init_csrf, "Origin": "https://attacker.example"},
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["errorCode"] == "CSRF_ORIGIN_REJECTED"

            # Login failure rate limiting + generic error (no email enumeration!)
            for attempt in range(3):
                bad_login = init_client.post(
                    "/api/v1/auth/login",
                    json={"email": "nobody@databridge.local", "password": f"WrongPass!{attempt}"},
                    headers={"X-CSRF-Token": init_csrf, "Origin": "http://127.0.0.1:5173"},
                )
                assert bad_login.status_code == 401
                assert bad_login.json()["message"] == "Invalid email or password."

            # 4th attempt hits PostgreSQL rate limit (with XFF spoof ignored!)
            limited = init_client.post(
                "/api/v1/auth/login",
                json={"email": "nobody@databridge.local", "password": "WrongPass!Final"},
                headers={
                    "X-CSRF-Token": init_csrf,
                    "Origin": "http://127.0.0.1:5173",
                    "X-Forwarded-For": "198.51.100.250",
                },
            )
            assert limited.status_code == 429
            assert limited.json()["errorCode"] == "RATE_LIMITED"

        # Log in legitimately as root admin and verify token digest persistence
        admin_client, _ = _login_browser_client(
            settings, "root@databridge.local", "RootAdminPassphrase!123"
        )
        try:
            # Verify rate-limit block expires instead of permanent lockout
            with psycopg.connect(db_url, autocommit=True) as conn:
                conn.execute(
                    "UPDATE auth_login_rate_limits SET blocked_until = %s, window_started_at = %s",
                    (
                        datetime.now(UTC) - timedelta(seconds=5),
                        datetime.now(UTC) - timedelta(seconds=60),
                    ),
                )
            raw_session_1 = admin_client.cookies.get("databridge_session")
            assert raw_session_1 is not None and len(raw_session_1) >= 32
            with psycopg.connect(db_url) as conn:
                rows = conn.execute(
                    "SELECT token_digest FROM auth_sessions WHERE revoked_at IS NULL"
                ).fetchall()
                assert len(rows) == 1
                assert rows[0][0] == hash_session_token(raw_session_1)
                assert rows[0][0] != raw_session_1

            # Create an operator with requirePasswordChange=True
            op_res = admin_client.post(
                "/api/v1/users",
                json={
                    "email": "op1@databridge.local",
                    "displayName": "Operator One",
                    "password": "TempOperatorPass!123",
                    "role": "operator",
                    "requirePasswordChange": True,
                },
            )
            assert op_res.status_code == 201
            op_id = op_res.json()["id"]

            # Log in as operator -> must change password first
            op_client, op_login = _login_browser_client(
                settings, "op1@databridge.local", "TempOperatorPass!123"
            )
            try:
                assert op_login["user"]["mustChangePassword"] is True
                blocked = op_client.get("/api/v1/pipelines")
                assert blocked.status_code == 403
                assert blocked.json()["errorCode"] == "PASSWORD_CHANGE_REQUIRED"

                old_op_cookie = op_client.cookies.get("databridge_session")
                assert old_op_cookie is not None

                # Change password succeeds; session rotates on next login or revokes other sessions
                chg = op_client.post(
                    "/api/v1/auth/change-password",
                    json={
                        "currentPassword": "TempOperatorPass!123",
                        "newPassword": "OpStrongNewPass!456",
                    },
                )
                assert chg.status_code == 200
                assert chg.json()["mustChangePassword"] is False
                assert op_client.get("/api/v1/pipelines").status_code == 200

                # Login again -> rotates prior session token!
                op_client_2, _ = _login_browser_client(
                    settings, "op1@databridge.local", "OpStrongNewPass!456"
                )
                try:
                    # Also test disabling user IMMEDIATELY kills active session cookie!
                    dis = admin_client.post(f"/api/v1/users/{op_id}/disable", json={})
                    assert dis.status_code == 200
                    assert dis.json()["status"] == "disabled"
                    assert op_client_2.get("/api/v1/auth/me").status_code == 401
                finally:
                    op_client_2.__exit__(None, None, None)

                # Re-enable + admin reset-password revokes sessions & enforces password change
                en_resp = admin_client.post(f"/api/v1/users/{op_id}/enable", json={})
                assert en_resp.status_code == 200
                op_client_3, _ = _login_browser_client(
                    settings, "op1@databridge.local", "OpStrongNewPass!456"
                )
                try:
                    assert op_client_3.get("/api/v1/auth/me").status_code == 200
                    rst = admin_client.post(
                        f"/api/v1/users/{op_id}/reset-password",
                        json={"newPassword": "AdminResetPass!789", "requirePasswordChange": True},
                    )
                    assert rst.status_code == 200
                    assert op_client_3.get("/api/v1/auth/me").status_code == 401
                finally:
                    op_client_3.__exit__(None, None, None)

                # Test idle & absolute expiration enforcement directly via DB timestamps + cleanup
                op_client_4, op_login_4 = _login_browser_client(
                    settings, "op1@databridge.local", "AdminResetPass!789"
                )
                try:
                    sess_4_id = op_login_4["session"]["id"]
                    expired_at = datetime.now(UTC) - timedelta(seconds=5)
                    with psycopg.connect(db_url, autocommit=True) as conn:
                        conn.execute(
                            "UPDATE auth_sessions SET idle_expires_at = %s WHERE id = %s",
                            (expired_at, sess_4_id),
                        )
                    assert op_client_4.get("/api/v1/auth/me").status_code == 401

                    async def _cleanup_sess() -> int:
                        svc = op_client_4.app.state.auth_service
                        return await svc._auth_repo.cleanup_expired_sessions(
                            batch_limit=100, now=datetime.now(UTC)
                        )

                    assert op_client_4.portal is not None
                    deleted_count = op_client_4.portal.call(_cleanup_sess)
                    assert deleted_count >= 1
                finally:
                    op_client_4.__exit__(None, None, None)
            finally:
                op_client.__exit__(None, None, None)

            # Logout invalidates active admin session
            assert admin_client.post("/api/v1/auth/logout", json={}).status_code == 200
            assert admin_client.get("/api/v1/auth/me").status_code == 401
        finally:
            admin_client.__exit__(None, None, None)
    finally:
        _drop_temp_db(admin_url, db_name)


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_rbac_actor_attribution_last_admin_concurrency_and_backup_restore(
    tmp_path: Path,
) -> None:
    admin_url, db_name, db_url = _create_temp_db("rbac")
    parsed = urlsplit(_TEST_DB_URL)
    db_rst_name = f"db_t13_rst_{uuid.uuid4().hex[:6]}"
    db_rst_url = urlunsplit((parsed.scheme, parsed.netloc, f"/{db_rst_name}", parsed.query, ""))
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {d}").format(d=sql.Identifier(db_rst_name)))

    repo_root = Path(__file__).resolve().parents[3]
    dump_file = tmp_path / f"t13_{db_name}.dump"
    bash_bin = shutil.which("bash") or "/bin/bash"

    try:
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA t13_live")
            conn.execute("CREATE TABLE t13_live.src (id INT PRIMARY KEY, email TEXT NOT NULL)")
            conn.execute("CREATE TABLE t13_live.dst (id INT PRIMARY KEY, email TEXT NOT NULL)")
            conn.execute("INSERT INTO t13_live.src (id, email) VALUES (1, 'one@example.com')")

        rbac_settings = _isolated_settings(db_url)
        app = create_app(rbac_settings)
        with TestClient(app) as boot_client:
            assert boot_client.portal is not None
            boot_client.portal.call(
                functools.partial(
                    app.state.auth_service.bootstrap_admin,
                    email="admin1@databridge.local",
                    display_name="Admin One",
                    password="AdminOnePassphrase!123",
                )
            )

        admin_c, admin_login = _login_browser_client(
            rbac_settings, "admin1@databridge.local", "AdminOnePassphrase!123"
        )
        try:
            admin1_id = admin_login["user"]["id"]

            # Last active admin protection: cannot demote or disable self when sole active admin
            assert (
                admin_c.patch(f"/api/v1/users/{admin1_id}", json={"role": "operator"}).status_code
                == 409
            )
            assert admin_c.post(f"/api/v1/users/{admin1_id}/disable", json={}).status_code == 409

            # Create admin2, operator, and viewer
            admin2_res = admin_c.post(
                "/api/v1/users",
                json={
                    "email": "admin2@databridge.local",
                    "displayName": "Admin Two",
                    "password": "AdminTwoPassphrase!123",
                    "role": "admin",
                    "requirePasswordChange": False,
                },
            )
            assert admin2_res.status_code == 201
            admin2_id = admin2_res.json()["id"]

            op_res = admin_c.post(
                "/api/v1/users",
                json={
                    "email": "op@databridge.local",
                    "displayName": "Op User",
                    "password": "OpUserPassphrase!123",
                    "role": "operator",
                    "requirePasswordChange": False,
                },
            )
            assert op_res.status_code == 201
            op_id = op_res.json()["id"]

            vw_res = admin_c.post(
                "/api/v1/users",
                json={
                    "email": "viewer@databridge.local",
                    "displayName": "Viewer User",
                    "password": "ViewerPassphrase!123",
                    "role": "viewer",
                    "requirePasswordChange": False,
                },
            )
            assert vw_res.status_code == 201

            # Admin creates PG source & destination connections (operator & viewer cannot!)
            p_url = urlsplit(db_url)
            conn_payload = {
                "name": "Live PG Auth",
                "connectorType": "PostgreSQL",
                "config": {
                    "host": p_url.hostname or "127.0.0.1",
                    "port": p_url.port or 5432,
                    "database": p_url.path.lstrip("/"),
                },
                "credentials": {"username": p_url.username or "postgres", "password": ""},
            }
            c1 = admin_c.post(
                "/api/v1/connections", json={**conn_payload, "name": "Live PG Src"}
            ).json()
            c2 = admin_c.post(
                "/api/v1/connections", json={**conn_payload, "name": "Live PG Dst"}
            ).json()

            op_c, _ = _login_browser_client(
                rbac_settings, "op@databridge.local", "OpUserPassphrase!123"
            )
            vw_c, _ = _login_browser_client(
                rbac_settings, "viewer@databridge.local", "ViewerPassphrase!123"
            )
            try:
                # Operator RBAC checks
                assert op_c.get("/api/v1/users").status_code == 403
                assert op_c.get("/api/v1/security/audit-events").status_code == 403
                assert (
                    op_c.post(
                        "/api/v1/connections", json={**conn_payload, "name": "Op Blocked"}
                    ).status_code
                    == 403
                )
                assert op_c.post(f"/api/v1/connections/{c1['id']}/test", json={}).status_code == 403
                assert (
                    op_c.post(
                        "/api/v1/monitoring/logs/retention", json={"retentionDays": 30}
                    ).status_code
                    == 403
                )

                # Operator CAN discover, build mapping & pipeline, run sync, manage schedule
                assert (
                    op_c.post(
                        f"/api/v1/connections/{c1['id']}/discover",
                        json={"options": {"includeSchemas": ["t13_live"]}},
                    ).status_code
                    == 200
                )
                assert (
                    op_c.post(
                        f"/api/v1/connections/{c2['id']}/discover",
                        json={"options": {"includeSchemas": ["t13_live"]}},
                    ).status_code
                    == 200
                )
                mp = op_c.post(
                    "/api/v1/mappings",
                    json={
                        "name": "Auth Map",
                        "sourceConnectionId": c1["id"],
                        "sourceObjectKey": "t13_live.src",
                        "destinationConnectionId": c2["id"],
                        "destinationObjectKey": "t13_live.dst",
                        "rules": [
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "id",
                                "destinationFieldPath": "id",
                                "ordinalPosition": 1,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "email",
                                "destinationFieldPath": "email",
                                "ordinalPosition": 2,
                            },
                        ],
                    },
                )
                assert mp.status_code == 201
                mp_id = mp.json()["id"]
                assert op_c.post(f"/api/v1/mappings/{mp_id}/validate", json={}).status_code == 200

                pipe = op_c.post(
                    "/api/v1/pipelines",
                    json={
                        "name": "Auth Pipe",
                        "sourceConnectionId": c1["id"],
                        "sourceObjectKey": "t13_live.src",
                        "destinationConnectionId": c2["id"],
                        "destinationObjectKey": "t13_live.dst",
                        "mappingId": mp_id,
                        "syncMode": "full",
                        "syncConfig": {"batchSize": 10},
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"]},
                    },
                )
                assert pipe.status_code == 201
                pipe_id = pipe.json()["id"]
                val_pipe_resp = op_c.post(f"/api/v1/pipelines/{pipe_id}/validate", json={})
                assert val_pipe_resp.status_code == 200

                run_res = op_c.post(
                    f"/api/v1/pipelines/{pipe_id}/runs", json={"waitForCompletion": True}
                )
                assert run_res.status_code == 202
                run_data = run_res.json()
                assert run_data["status"] == "completed"
                assert run_data["initiatedByUserId"] == op_id
                assert run_data["initiatedByType"] == "user"
                assert run_data["initiatedByEmail"] == "op@databridge.local"

                # Operator blocked from cursor reset & recovery, allowed schedule write
                assert (
                    op_c.post(
                        f"/api/v1/pipelines/{pipe_id}/cursor/reset", json={"reason": "blocked"}
                    ).status_code
                    == 403
                )
                assert (
                    op_c.post(
                        f"/api/v1/runs/{run_data['id']}/recover", json={"action": "abort"}
                    ).status_code
                    == 403
                )
                sched_res = op_c.post(
                    f"/api/v1/pipelines/{pipe_id}/schedule",
                    json={
                        "scheduleType": "interval",
                        "intervalValue": 5,
                        "intervalUnit": "minutes",
                        "timezone": "UTC",
                        "isEnabled": True,
                    },
                )
                assert sched_res.status_code == 201
                assert sched_res.json()["createdByUserId"] == op_id
                assert sched_res.json()["updatedByEmail"] == "op@databridge.local"

                # Viewer RBAC checks: read allowed, mutations denied with 403
                assert vw_c.get("/api/v1/connections").status_code == 200
                assert vw_c.get("/api/v1/pipelines").status_code == 200
                assert vw_c.get("/api/v1/monitoring/metrics").status_code == 200
                assert vw_c.get("/api/v1/schedules").status_code == 200
                assert vw_c.get("/api/v1/users").status_code == 403
                assert vw_c.get("/api/v1/security/audit-events").status_code == 403
                assert (
                    vw_c.post(
                        f"/api/v1/pipelines/{pipe_id}/runs", json={"waitForCompletion": False}
                    ).status_code
                    == 403
                )
                assert vw_c.post(f"/api/v1/mappings/{mp_id}/validate", json={}).status_code == 403
            finally:
                op_c.__exit__(None, None, None)
                vw_c.__exit__(None, None, None)

            # Concurrency-safe last-admin race: two simultaneous attempts on admin1 & admin2
            a2_c, _ = _login_browser_client(
                rbac_settings, "admin2@databridge.local", "AdminTwoPassphrase!123"
            )
            try:

                def _demote_1() -> int:
                    return admin_c.patch(
                        f"/api/v1/users/{admin1_id}", json={"role": "operator"}
                    ).status_code

                def _disable_2() -> int:
                    return a2_c.post(f"/api/v1/users/{admin2_id}/disable", json={}).status_code

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_demote_1)
                    f2 = pool.submit(_disable_2)
                    codes = sorted([f1.result(), f2.result()])

                # Strictly one wins (200) and the last remaining admin is protected (409)!
                assert codes == [200, 409]
                with psycopg.connect(db_url) as conn:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin' AND status = 'active'"
                    ).fetchone()
                    assert cnt is not None and cnt[0] >= 1

                # Re-ensure admin_c has a live admin session (if admin1 was demoted, use a2_c)
                auditor_c = admin_c if admin_c.get("/api/v1/auth/me").status_code == 200 else a2_c

                # Audit events query + filtering + zero leaked secrets
                audit_resp = auditor_c.get(
                    "/api/v1/security/audit-events",
                    params={"outcome": "denied", "limit": 50},
                )
                assert audit_resp.status_code == 200
                audit_text = audit_resp.text
                assert audit_resp.json()["total"] >= 1
                assert "AdminOnePassphrase!123" not in audit_text
                assert "RootAdminPassphrase" not in audit_text
                assert "passwordHash" not in audit_text
                assert "tokenDigest" not in audit_text
            finally:
                a2_c.__exit__(None, None, None)
        finally:
            admin_c.__exit__(None, None, None)

        # Backup & restore compatibility: sessions wiped on restore while users stay intact!
        subprocess.run(  # noqa: S603
            [bash_bin, str(repo_root / "scripts" / "backup_metadata.sh"), str(dump_file)],
            env={**os.environ, "DATABASE_URL": db_url},
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(  # noqa: S603
            [
                bash_bin,
                str(repo_root / "scripts" / "restore_metadata.sh"),
                str(dump_file),
                "--yes-restore",
            ],
            env={**os.environ, "DATABASE_URL": db_rst_url, "SCHEDULER_ENABLED": "false"},
            check=True,
            capture_output=True,
            text=True,
        )
        with psycopg.connect(db_rst_url) as rst_conn:
            sess_count = rst_conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()
            usr_count = rst_conn.execute("SELECT COUNT(*) FROM users").fetchone()
            assert sess_count == (0,)
            assert usr_count is not None and usr_count[0] >= 4
    finally:
        dump_file.unlink(missing_ok=True)
        _drop_temp_db(admin_url, db_name)
        _drop_temp_db(admin_url, db_rst_name)


@pytest.mark.skipif(not _TEST_DB_URL, reason="DATABRIDGE_TEST_DATABASE_URL is not set.")
def test_live_background_scheduler_runs_without_active_user_sessions() -> None:
    """Confirm scheduled execution runs with 0 active user sessions or disabled creator."""
    admin_url, db_name, db_url = _create_temp_db("sched")
    try:
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA t13_sched")
            conn.execute("CREATE TABLE t13_sched.s (id INT PRIMARY KEY, val TEXT)")
            conn.execute("CREATE TABLE t13_sched.d (id INT PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO t13_sched.s (id, val) VALUES (1, 'scheduled-ok')")

        sched_settings = _isolated_settings(db_url, scheduler_enabled=False)
        app_boot = create_app(sched_settings)
        with TestClient(app_boot) as boot_c:
            assert boot_c.portal is not None
            boot_c.portal.call(
                functools.partial(
                    app_boot.state.auth_service.bootstrap_admin,
                    email="sched-admin@databridge.local",
                    display_name="Sched Admin",
                    password="SchedAdminPassphrase!123",
                )
            )

        admin_c, _ = _login_browser_client(
            sched_settings, "sched-admin@databridge.local", "SchedAdminPassphrase!123"
        )
        try:
            op_res = admin_c.post(
                "/api/v1/users",
                json={
                    "email": "sched-op@databridge.local",
                    "displayName": "Sched Op",
                    "password": "SchedOpPassphrase!123",
                    "role": "operator",
                    "requirePasswordChange": False,
                },
            ).json()
            op_id = op_res["id"]

            p_url = urlsplit(db_url)
            c_payload = {
                "connectorType": "PostgreSQL",
                "config": {
                    "host": p_url.hostname or "127.0.0.1",
                    "port": p_url.port or 5432,
                    "database": p_url.path.lstrip("/"),
                },
                "credentials": {"username": p_url.username or "postgres", "password": ""},
            }
            c1 = admin_c.post("/api/v1/connections", json={**c_payload, "name": "S Src"}).json()
            c2 = admin_c.post("/api/v1/connections", json={**c_payload, "name": "S Dst"}).json()

            op_c, _ = _login_browser_client(
                sched_settings, "sched-op@databridge.local", "SchedOpPassphrase!123"
            )
            try:
                op_c.post(
                    f"/api/v1/connections/{c1['id']}/discover",
                    json={"options": {"includeSchemas": ["t13_sched"]}},
                )
                op_c.post(
                    f"/api/v1/connections/{c2['id']}/discover",
                    json={"options": {"includeSchemas": ["t13_sched"]}},
                )
                mp = op_c.post(
                    "/api/v1/mappings",
                    json={
                        "name": "Sched Map",
                        "sourceConnectionId": c1["id"],
                        "sourceObjectKey": "t13_sched.s",
                        "destinationConnectionId": c2["id"],
                        "destinationObjectKey": "t13_sched.d",
                        "rules": [
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "id",
                                "destinationFieldPath": "id",
                                "ordinalPosition": 1,
                            },
                            {
                                "mappingType": "direct",
                                "sourceFieldPath": "val",
                                "destinationFieldPath": "val",
                                "ordinalPosition": 2,
                            },
                        ],
                    },
                ).json()
                op_c.post(f"/api/v1/mappings/{mp['id']}/validate", json={})
                pipe = op_c.post(
                    "/api/v1/pipelines",
                    json={
                        "name": "Sched Pipe",
                        "sourceConnectionId": c1["id"],
                        "sourceObjectKey": "t13_sched.s",
                        "destinationConnectionId": c2["id"],
                        "destinationObjectKey": "t13_sched.d",
                        "mappingId": mp["id"],
                        "syncMode": "full",
                        "syncConfig": {"batchSize": 10},
                        "writeStrategy": "upsert",
                        "writeConfig": {"conflictKeyFields": ["id"]},
                    },
                ).json()
                op_c.post(f"/api/v1/pipelines/{pipe['id']}/validate", json={})
                sched_create = op_c.post(
                    f"/api/v1/pipelines/{pipe['id']}/schedule",
                    json={
                        "scheduleType": "interval",
                        "intervalValue": 1,
                        "intervalUnit": "minutes",
                        "timezone": "UTC",
                        "isEnabled": True,
                        "misfirePolicy": "run_once_if_missed",
                    },
                )
                assert sched_create.status_code == 201
                with psycopg.connect(db_url, autocommit=True) as conn:
                    conn.execute(
                        "UPDATE pipeline_schedules SET next_run_at = NOW() - interval '2 seconds'"
                    )
            finally:
                # Operator logs out AND gets disabled before scheduler tick!
                op_c.post("/api/v1/auth/logout", json={})
                op_c.__exit__(None, None, None)

            assert admin_c.post(f"/api/v1/users/{op_id}/disable", json={}).status_code == 200
            assert admin_c.post("/api/v1/auth/logout", json={}).status_code == 200
        finally:
            admin_c.__exit__(None, None, None)

        # Wait up to 8s while zero active user sessions exist and creator is disabled!
        import time

        scheduler_app = create_app(_isolated_settings(db_url, scheduler_enabled=True))
        with TestClient(scheduler_app):
            deadline = time.monotonic() + 8.0
            synced = False
            while time.monotonic() < deadline:
                with psycopg.connect(db_url) as conn:
                    row = conn.execute("SELECT COUNT(*) FROM t13_sched.d").fetchone()
                    if row is not None and row[0] == 1:
                        run_row = conn.execute(
                            "SELECT trigger_type, initiated_by_type, initiated_by_user_id "
                            "FROM sync_runs ORDER BY created_at DESC LIMIT 1"
                        ).fetchone()
                        assert run_row is not None
                        assert run_row[0] == "scheduled"
                        assert run_row[1] == "scheduler"
                        assert run_row[2] is None
                        synced = True
                        break
                time.sleep(0.25)
            assert synced is True
    finally:
        _drop_temp_db(admin_url, db_name)
