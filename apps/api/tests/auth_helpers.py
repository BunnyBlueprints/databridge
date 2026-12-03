"""Shared authentication & RBAC helpers for DataBridge backend tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_actor
from app.repositories.auth import SessionRecord, UserRecord
from app.schemas.auth import UserRole
from app.services.auth_security import hash_password
from app.services.auth_service import AuthenticatedActor, AuthService


def make_actor(
    *,
    role: UserRole = "admin",
    email: str | None = None,
    display_name: str = "Test Actor",
    user_id: uuid.UUID | None = None,
    must_change_password: bool = False,
) -> AuthenticatedActor:
    """Construct an in-memory AuthenticatedActor for offline dependency overrides."""
    now = datetime.now(UTC)
    uid = user_id or uuid.UUID("00000000-0000-0000-0000-000000000001")
    resolved_email = email or f"{role}@databridge.local"
    user = UserRecord(
        id=uid,
        email=resolved_email,
        normalized_email=resolved_email.lower(),
        display_name=display_name,
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$test$test",
        role=role,
        status="active",
        must_change_password=must_change_password,
        password_changed_at=now,
        last_login_at=now,
        disabled_at=None,
        created_at=now,
        updated_at=now,
    )
    session = SessionRecord(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        user_id=uid,
        token_digest="0" * 64,
        created_at=now,
        last_activity_at=now,
        idle_expires_at=now + timedelta(minutes=30),
        absolute_expires_at=now + timedelta(hours=12),
        revoked_at=None,
        revocation_reason=None,
        client_metadata={"userAgent": "pytest"},
    )
    return AuthenticatedActor(user=user, session=session)


def override_actor(
    app: FastAPI,
    *,
    role: UserRole = "admin",
    email: str | None = None,
    display_name: str = "Test Actor",
    user_id: uuid.UUID | None = None,
    must_change_password: bool = False,
) -> FastAPI:
    """Override get_current_actor on app for offline/unit tests without auth DB tables."""
    actor = make_actor(
        role=role,
        email=email,
        display_name=display_name,
        user_id=user_id,
        must_change_password=must_change_password,
    )
    app.dependency_overrides[get_current_actor] = lambda: actor
    return app


def login_live_test_client(
    client: TestClient,
    app: FastAPI,
    *,
    email: str = "live-test-admin@databridge.local",
    display_name: str = "Live Test Admin",
    password: str = "LiveAdminPassphrase!12345",
    role: UserRole = "admin",
) -> dict[str, Any]:
    """Ensure a test user exists in PostgreSQL, log in via HTTP, and attach CSRF headers."""
    auth_service: AuthService | None = getattr(app.state, "auth_service", None)
    if auth_service is None:
        raise RuntimeError("app.state.auth_service is not initialized.")

    status_resp = client.get("/api/v1/auth/status")
    assert status_resp.status_code == 200, status_resp.text
    csrf_token = status_resp.json()["csrfToken"]

    async def _ensure_test_user() -> None:
        now = datetime.now(UTC)
        normalized = email.strip().lower()
        existing = await auth_service._auth_repo.get_user_by_normalized_email(normalized)  # noqa: SLF001
        if existing is not None:
            await auth_service._auth_repo.update_password(  # noqa: SLF001
                str(existing.id),
                password_hash=hash_password(password),
                must_change_password=False,
                now=now,
                reason="test_harness_reset",
            )
            if existing.status != "active":
                await auth_service._auth_repo.enable_user(str(existing.id), now=now)  # noqa: SLF001
            if existing.role != role:
                await auth_service._auth_repo.update_user(  # noqa: SLF001
                    str(existing.id),
                    display_name=None,
                    role=role,
                    now=now,
                )
            return
        if not await auth_service.is_initialized() and role == "admin":
            await auth_service.bootstrap_admin(
                email=email,
                display_name=display_name,
                password=password,
            )
            return
        await auth_service._auth_repo.create_user(  # noqa: SLF001
            email=email,
            normalized_email=normalized,
            display_name=display_name,
            password_hash=hash_password(password),
            role=role,
            must_change_password=False,
        )

    assert client.portal is not None
    client.portal.call(_ensure_test_user)

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={
            "X-CSRF-Token": csrf_token,
            "Origin": "http://127.0.0.1:5173",
        },
    )
    assert login_resp.status_code == 200, login_resp.text
    login_data: dict[str, Any] = login_resp.json()
    client.headers["X-CSRF-Token"] = login_data["csrfToken"]
    client.headers["Origin"] = "http://127.0.0.1:5173"
    return login_data
