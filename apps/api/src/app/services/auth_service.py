"""Application authentication, session lifecycle, user management, and security audit service."""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request, status

from app.core.authz import permissions_for_role
from app.core.config import Settings
from app.db.errors import DatabaseError, DatabaseNotConfiguredError
from app.repositories.auth import (
    AuthRepository,
    SecurityAuditRepository,
    SessionRecord,
    UserRecord,
)
from app.schemas.auth import (
    AuditActorType,
    AuditOutcome,
    AuthMeResponse,
    ChangePasswordRequest,
    CreateUserRequest,
    LoginRequest,
    LoginResponse,
    ResetPasswordRequest,
    SecurityAuditEventListResponse,
    SessionRevocationResponse,
    UpdateUserRequest,
    UserListResponse,
    UserResponse,
    UserRole,
    UserStatus,
)
from app.schemas.connections import ConnectionApiError
from app.services.auth_security import (
    build_sanitized_client_metadata,
    extract_client_ip,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_and_validate_email,
    perform_dummy_password_check,
    sanitize_audit_context,
    validate_display_name,
    validate_password_policy,
    verify_password,
)

logger = logging.getLogger("databridge.api")

_INVALID_CREDENTIALS_MSG = "Invalid email or password."


def _parse_user_uuid(raw_id: str) -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise ConnectionApiError(
            error_code="USER_NOT_FOUND",
            message="User account not found.",
            http_status=status.HTTP_404_NOT_FOUND,
        ) from exc


@dataclass(frozen=True)
class AuthenticatedActor:
    """Validated authenticated principal and active session bound to a request."""

    user: UserRecord
    session: SessionRecord | None = None

    @property
    def user_id_str(self) -> str:
        return str(self.user.id)


class AuthService:
    """Orchestrates authentication, sessions, user administration, and security audits."""

    def __init__(
        self,
        *,
        auth_repo: AuthRepository,
        audit_repo: SecurityAuditRepository,
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._auth_repo = auth_repo
        self._audit_repo = audit_repo
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        current = self._clock()
        return current if current.tzinfo is not None else current.replace(tzinfo=UTC)

    async def is_initialized(self) -> bool:
        """Return True when at least one active administrator account exists."""
        if not self._settings.database_enabled:
            return False
        try:
            return await self._auth_repo.has_active_admin()
        except DatabaseNotConfiguredError:
            return False

    async def bootstrap_admin(
        self,
        *,
        email: str,
        display_name: str,
        password: str,
    ) -> UserResponse:
        """Atomically create an administrator account via CLI bootstrap."""
        if not self._settings.database_enabled:
            raise DatabaseNotConfiguredError(
                "DATABASE_URL must be configured before bootstrapping an administrator."
            )
        trimmed_email, normalized_email = normalize_and_validate_email(email)
        clean_name = validate_display_name(display_name)
        validate_password_policy(
            password,
            min_length=self._settings.auth_password_min_length,
            max_length=self._settings.auth_password_max_length,
        )
        password_digest = hash_password(password)
        now = self._now()

        async with self._auth_repo.transaction() as conn:
            created = await self._auth_repo.create_user(
                email=trimmed_email,
                normalized_email=normalized_email,
                display_name=clean_name,
                password_hash=password_digest,
                role="admin",
                must_change_password=False,
                now=now,
                conn=conn,
            )
            await self._audit_repo.insert_event(
                actor_user_id=None,
                actor_email="cli",
                actor_type="cli",
                event_type="auth.admin_bootstrap",
                target_resource_type="user",
                target_resource_id=str(created.id),
                outcome="success",
                context=sanitize_audit_context({"email": created.email, "role": created.role}),
                now=now,
                conn=conn,
            )
            return created.to_response()

    async def login(
        self,
        payload: LoginRequest,
        *,
        request: Request,
    ) -> tuple[LoginResponse, str]:
        """Authenticate email/password, enforce rate limits, and issue rotated session token."""
        if not self._settings.database_enabled:
            raise ConnectionApiError(
                error_code="DATABASE_UNAVAILABLE",
                message="Authentication database is not configured.",
                http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        now = self._now()
        client_ip = extract_client_ip(request, self._settings)
        ip_bucket = f"ip:{client_ip}"

        # Normalize email gently; malformed emails still trigger generic error & IP rate-limit.
        raw_email = (payload.email or "").strip()
        normalized_email = raw_email.lower()
        email_bucket = f"email:{normalized_email}" if normalized_email else None

        if await self._auth_repo.is_login_rate_limited(ip_bucket, now=now) or (
            email_bucket is not None
            and await self._auth_repo.is_login_rate_limited(email_bucket, now=now)
        ):
            raise ConnectionApiError(
                error_code="RATE_LIMITED",
                message="Too many login attempts. Please wait before trying again.",
                http_status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Reject null bytes / oversized inputs cleanly without silent truncation.
        raw_pw = payload.password or ""
        if (
            not raw_email
            or len(raw_email) > 320
            or not raw_pw
            or "\x00" in raw_pw
            or len(raw_pw) > self._settings.auth_password_max_length
        ):
            perform_dummy_password_check("invalid")
            await self._handle_failed_login(
                ip_bucket=ip_bucket,
                email_bucket=email_bucket,
                client_ip=client_ip,
                attempted_email=normalized_email,
                user=None,
                reason="malformed_input",
                now=now,
            )
            raise ConnectionApiError(
                error_code="AUTHENTICATION_FAILED",
                message=_INVALID_CREDENTIALS_MSG,
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        user = await self._auth_repo.get_user_by_normalized_email(normalized_email)
        if user is None:
            perform_dummy_password_check(raw_pw)
            await self._handle_failed_login(
                ip_bucket=ip_bucket,
                email_bucket=email_bucket,
                client_ip=client_ip,
                attempted_email=normalized_email,
                user=None,
                reason="invalid_credentials",
                now=now,
            )
            raise ConnectionApiError(
                error_code="AUTHENTICATION_FAILED",
                message=_INVALID_CREDENTIALS_MSG,
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        verified, needs_rehash = verify_password(user.password_hash, raw_pw)
        if not verified or user.status != "active":
            reason = (
                "account_disabled"
                if (verified and user.status != "active")
                else "invalid_credentials"
            )
            await self._handle_failed_login(
                ip_bucket=ip_bucket,
                email_bucket=email_bucket,
                client_ip=client_ip,
                attempted_email=normalized_email,
                user=user,
                reason=reason,
                now=now,
            )
            raise ConnectionApiError(
                error_code="AUTHENTICATION_FAILED",
                message=_INVALID_CREDENTIALS_MSG,
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        # Clear email failure window on success; leave IP window to prevent distributed bypass?
        # Clearing email bucket prevents residual failures locking out the legitimate user.
        if email_bucket is not None:
            await self._auth_repo.clear_login_rate_limit(email_bucket)

        raw_token = generate_session_token()
        token_digest = hash_session_token(raw_token)
        idle_expires_at = now + timedelta(seconds=self._settings.auth_session_idle_timeout_seconds)
        absolute_expires_at = now + timedelta(
            seconds=self._settings.auth_session_absolute_lifetime_seconds
        )
        if idle_expires_at > absolute_expires_at:
            idle_expires_at = absolute_expires_at

        existing_cookie = request.cookies.get(self._settings.auth_cookie_name)
        rotate_from_digest = hash_session_token(existing_cookie) if existing_cookie else None
        new_hash = hash_password(raw_pw) if needs_rehash else None
        client_meta = build_sanitized_client_metadata(request, self._settings)

        async with self._auth_repo.transaction() as conn:
            updated_user, session = await self._auth_repo.record_successful_login(
                str(user.id),
                new_password_hash=new_hash,
                token_digest=token_digest,
                idle_expires_at=idle_expires_at,
                absolute_expires_at=absolute_expires_at,
                client_metadata=client_meta,
                rotate_from_digest=rotate_from_digest,
                now=now,
                conn=conn,
            )
            await self._audit_repo.insert_event(
                actor_user_id=str(updated_user.id),
                actor_email=updated_user.email,
                actor_type="user",
                event_type="auth.login.success",
                target_resource_type="session",
                target_resource_id=str(session.id),
                outcome="success",
                context=sanitize_audit_context({"clientIp": client_ip, "role": updated_user.role}),
                now=now,
                conn=conn,
            )

        # Best-effort bounded cleanup of old expired sessions & stale rate limit buckets.
        await self._best_effort_cleanup(now=now)

        login_resp = LoginResponse(
            user=updated_user.to_response(),
            permissions=permissions_for_role(updated_user.role),
            session=session.to_info(),
            csrfToken="",
        )
        return login_resp, raw_token

    async def _handle_failed_login(
        self,
        *,
        ip_bucket: str,
        email_bucket: str | None,
        client_ip: str,
        attempted_email: str,
        user: UserRecord | None,
        reason: str,
        now: datetime,
    ) -> None:
        ip_blocked, ip_suppressed = await self._auth_repo.record_login_failure(
            ip_bucket,
            now=now,
            window_seconds=self._settings.auth_login_rate_limit_window_seconds,
            max_attempts=self._settings.auth_login_rate_limit_ip_max_attempts,
            lockout_seconds=self._settings.auth_login_rate_limit_lockout_seconds,
        )
        email_blocked = False
        email_suppressed = False
        if email_bucket is not None:
            email_blocked, email_suppressed = await self._auth_repo.record_login_failure(
                email_bucket,
                now=now,
                window_seconds=self._settings.auth_login_rate_limit_window_seconds,
                max_attempts=self._settings.auth_login_rate_limit_email_max_attempts,
                lockout_seconds=self._settings.auth_login_rate_limit_lockout_seconds,
            )

        if not (ip_suppressed or email_suppressed):
            await self.record_audit_best_effort(
                actor_user_id=str(user.id) if user is not None else None,
                actor_email=user.email if user is not None else (attempted_email[:320] or None),
                actor_type="user" if user is not None else "anonymous",
                event_type="auth.login.failure",
                target_resource_type="user",
                target_resource_id=str(user.id) if user is not None else None,
                outcome="failure",
                context={
                    "reason": reason,
                    "clientIp": client_ip,
                    "rateLimitTriggered": ip_blocked or email_blocked,
                },
                now=now,
            )

    async def _best_effort_cleanup(self, *, now: datetime) -> None:
        try:
            await self._auth_repo.cleanup_expired_sessions(
                batch_limit=self._settings.auth_session_cleanup_batch_limit,
                now=now,
            )
            await self._auth_repo.cleanup_stale_rate_limits(
                now=now,
                window_seconds=self._settings.auth_login_rate_limit_window_seconds,
                batch_limit=200,
            )
        except Exception as exc:
            logger.debug("Bounded session cleanup skipped: %s", type(exc).__name__)

    async def authenticate_session_token(self, raw_token: str | None) -> AuthenticatedActor:
        """Validate session cookie token against PostgreSQL and enforce user status & timeouts."""
        if not self._settings.database_enabled:
            raise ConnectionApiError(
                error_code="AUTHENTICATION_REQUIRED",
                message="Authentication is required.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )
        if not raw_token or not raw_token.strip():
            raise ConnectionApiError(
                error_code="AUTHENTICATION_REQUIRED",
                message="Authentication is required.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        digest = hash_session_token(raw_token.strip())
        try:
            found = await self._auth_repo.get_session_and_user_by_digest(digest)
        except DatabaseNotConfiguredError as exc:
            raise ConnectionApiError(
                error_code="AUTHENTICATION_REQUIRED",
                message="Authentication is required.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            ) from exc

        if found is None:
            raise ConnectionApiError(
                error_code="SESSION_INVALID",
                message="Session is invalid or has expired.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        session, user = found
        now = self._now()

        if session.revoked_at is not None:
            raise ConnectionApiError(
                error_code="SESSION_REVOKED",
                message="Session has been revoked.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )
        if now >= session.absolute_expires_at or now >= session.idle_expires_at:
            await self._auth_repo.revoke_session_by_digest(digest, now=now, reason="expired")
            raise ConnectionApiError(
                error_code="SESSION_EXPIRED",
                message="Session has expired. Please sign in again.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )
        if user.status != "active":
            await self._auth_repo.revoke_user_sessions(
                str(user.id), now=now, reason="user_disabled"
            )
            raise ConnectionApiError(
                error_code="ACCOUNT_DISABLED",
                message="Your account has been disabled.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        new_idle = min(
            session.absolute_expires_at,
            now + timedelta(seconds=self._settings.auth_session_idle_timeout_seconds),
        )
        await self._auth_repo.touch_session(
            str(session.id),
            now=now,
            new_idle_expires_at=new_idle,
        )
        refreshed_session = SessionRecord(
            id=session.id,
            user_id=session.user_id,
            token_digest=session.token_digest,
            created_at=session.created_at,
            last_activity_at=now,
            idle_expires_at=new_idle,
            absolute_expires_at=session.absolute_expires_at,
            revoked_at=session.revoked_at,
            revocation_reason=session.revocation_reason,
            client_metadata=session.client_metadata,
        )
        return AuthenticatedActor(user=user, session=refreshed_session)

    async def logout(self, actor: AuthenticatedActor, *, raw_token: str | None) -> None:
        """Revoke the current session and record logout audit telemetry."""
        now = self._now()
        revoked_id: str | None = str(actor.session.id) if actor.session else None
        if raw_token:
            digest = hash_session_token(raw_token.strip())
            revoked = await self._auth_repo.revoke_session_by_digest(
                digest, now=now, reason="logout"
            )
            if revoked is not None:
                revoked_id = str(revoked.id)
        await self.record_audit_best_effort(
            actor_user_id=str(actor.user.id),
            actor_email=actor.user.email,
            actor_type="user",
            event_type="auth.logout",
            target_resource_type="session",
            target_resource_id=revoked_id,
            outcome="success",
            context={},
            now=now,
        )

    async def build_me_response(
        self, actor: AuthenticatedActor, *, csrf_token: str
    ) -> AuthMeResponse:
        initialized = await self.is_initialized()
        return AuthMeResponse(
            initialized=initialized,
            user=actor.user.to_response(),
            permissions=permissions_for_role(actor.user.role),
            session=actor.session.to_info() if actor.session else None,
            csrfToken=csrf_token,
        )

    async def change_own_password(
        self,
        actor: AuthenticatedActor,
        payload: ChangePasswordRequest,
        *,
        request: Request,
    ) -> tuple[UserResponse, str | None]:
        """Verify current password, enforce password policy, update hash, and rotate session."""
        verified, _ = verify_password(actor.user.password_hash, payload.currentPassword)
        if not verified:
            await self.record_audit_best_effort(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="auth.password_changed",
                target_resource_type="user",
                target_resource_id=str(actor.user.id),
                outcome="failure",
                context={"reason": "invalid_current_password"},
            )
            raise ConnectionApiError(
                error_code="INVALID_CURRENT_PASSWORD",
                message="Current password is incorrect.",
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        validate_password_policy(
            payload.newPassword,
            min_length=self._settings.auth_password_min_length,
            max_length=self._settings.auth_password_max_length,
        )
        if payload.newPassword == payload.currentPassword:
            raise ConnectionApiError(
                error_code="INVALID_PASSWORD",
                message="New password must differ from your current password.",
                http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

        new_hash = hash_password(payload.newPassword)
        now = self._now()
        current_session_id = str(actor.session.id) if actor.session else None
        new_raw_token: str | None = None

        async with self._auth_repo.transaction() as conn:
            updated_user, revoked_others = await self._auth_repo.update_password(
                str(actor.user.id),
                password_hash=new_hash,
                must_change_password=False,
                now=now,
                reason="password_changed",
                keep_session_id=current_session_id,
                conn=conn,
            )
            if actor.session is not None:
                new_raw_token = generate_session_token()
                new_digest = hash_session_token(new_raw_token)
                idle_exp = min(
                    actor.session.absolute_expires_at,
                    now + timedelta(seconds=self._settings.auth_session_idle_timeout_seconds),
                )
                await self._auth_repo.rotate_session_token(
                    str(actor.session.id),
                    user_id=str(actor.user.id),
                    new_token_digest=new_digest,
                    idle_expires_at=idle_exp,
                    absolute_expires_at=actor.session.absolute_expires_at,
                    client_metadata=build_sanitized_client_metadata(request, self._settings),
                    now=now,
                    conn=conn,
                )

            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="auth.password_changed",
                target_resource_type="user",
                target_resource_id=str(actor.user.id),
                outcome="success",
                context=sanitize_audit_context({"revokedOtherSessions": revoked_others}),
                now=now,
                conn=conn,
            )
            return updated_user.to_response(), new_raw_token

    async def list_users(
        self,
        *,
        search_query: str | None = None,
        role: UserRole | None = None,
        status_filter: UserStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> UserListResponse:
        users, total = await self._auth_repo.list_users(
            search_query=search_query,
            role=role,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )
        return UserListResponse(
            items=[u.to_response() for u in users],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_user(self, user_id: str) -> UserResponse:
        parsed_id = _parse_user_uuid(user_id)
        user = await self._auth_repo.get_user_by_id(parsed_id)
        if user is None:
            raise ConnectionApiError(
                error_code="USER_NOT_FOUND",
                message="User account not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        return user.to_response()

    async def create_user(
        self,
        actor: AuthenticatedActor,
        payload: CreateUserRequest,
    ) -> UserResponse:
        trimmed_email, normalized_email = normalize_and_validate_email(payload.email)
        clean_name = validate_display_name(payload.displayName)
        validate_password_policy(
            payload.password,
            min_length=self._settings.auth_password_min_length,
            max_length=self._settings.auth_password_max_length,
        )
        password_hash = hash_password(payload.password)
        now = self._now()

        async with self._auth_repo.transaction() as conn:
            created = await self._auth_repo.create_user(
                email=trimmed_email,
                normalized_email=normalized_email,
                display_name=clean_name,
                password_hash=password_hash,
                role=payload.role,
                must_change_password=payload.requirePasswordChange,
                now=now,
                conn=conn,
            )
            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="user.created",
                target_resource_type="user",
                target_resource_id=str(created.id),
                outcome="success",
                context=sanitize_audit_context(
                    {
                        "email": created.email,
                        "role": created.role,
                        "requirePasswordChange": created.must_change_password,
                    }
                ),
                now=now,
                conn=conn,
            )
            return created.to_response()

    async def update_user(
        self,
        actor: AuthenticatedActor,
        user_id: str,
        payload: UpdateUserRequest,
    ) -> UserResponse:
        parsed_id = _parse_user_uuid(user_id)
        clean_name = (
            validate_display_name(payload.displayName) if payload.displayName is not None else None
        )
        now = self._now()

        async with self._auth_repo.transaction() as conn:
            before, after, revoked_sessions = await self._auth_repo.update_user(
                parsed_id,
                display_name=clean_name,
                role=payload.role,
                now=now,
                conn=conn,
            )
            if before.role != after.role:
                await self._audit_repo.insert_event(
                    actor_user_id=str(actor.user.id),
                    actor_email=actor.user.email,
                    actor_type="user",
                    event_type="user.role_changed",
                    target_resource_type="user",
                    target_resource_id=str(after.id),
                    outcome="success",
                    context=sanitize_audit_context(
                        {
                            "targetEmail": after.email,
                            "previousRole": before.role,
                            "newRole": after.role,
                            "revokedSessions": revoked_sessions,
                        }
                    ),
                    now=now,
                    conn=conn,
                )
            elif before.display_name != after.display_name:
                await self._audit_repo.insert_event(
                    actor_user_id=str(actor.user.id),
                    actor_email=actor.user.email,
                    actor_type="user",
                    event_type="user.updated",
                    target_resource_type="user",
                    target_resource_id=str(after.id),
                    outcome="success",
                    context=sanitize_audit_context({"targetEmail": after.email}),
                    now=now,
                    conn=conn,
                )
            return after.to_response()

    async def disable_user(self, actor: AuthenticatedActor, user_id: str) -> UserResponse:
        parsed_id = _parse_user_uuid(user_id)
        now = self._now()
        async with self._auth_repo.transaction() as conn:
            disabled_user, revoked = await self._auth_repo.disable_user(
                parsed_id, now=now, conn=conn
            )
            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="user.disabled",
                target_resource_type="user",
                target_resource_id=str(disabled_user.id),
                outcome="success",
                context=sanitize_audit_context(
                    {"targetEmail": disabled_user.email, "revokedSessions": revoked}
                ),
                now=now,
                conn=conn,
            )
            return disabled_user.to_response()

    async def enable_user(self, actor: AuthenticatedActor, user_id: str) -> UserResponse:
        parsed_id = _parse_user_uuid(user_id)
        now = self._now()
        async with self._auth_repo.transaction() as conn:
            enabled_user = await self._auth_repo.enable_user(parsed_id, now=now, conn=conn)
            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="user.enabled",
                target_resource_type="user",
                target_resource_id=str(enabled_user.id),
                outcome="success",
                context=sanitize_audit_context({"targetEmail": enabled_user.email}),
                now=now,
                conn=conn,
            )
            return enabled_user.to_response()

    async def reset_user_password(
        self,
        actor: AuthenticatedActor,
        user_id: str,
        payload: ResetPasswordRequest,
    ) -> UserResponse:
        parsed_id = _parse_user_uuid(user_id)
        validate_password_policy(
            payload.newPassword,
            min_length=self._settings.auth_password_min_length,
            max_length=self._settings.auth_password_max_length,
        )
        password_hash = hash_password(payload.newPassword)
        now = self._now()

        async with self._auth_repo.transaction() as conn:
            updated_user, revoked = await self._auth_repo.update_password(
                parsed_id,
                password_hash=password_hash,
                must_change_password=payload.requirePasswordChange,
                now=now,
                reason="admin_password_reset",
                keep_session_id=None,
                conn=conn,
            )
            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="user.password_reset",
                target_resource_type="user",
                target_resource_id=str(updated_user.id),
                outcome="success",
                context=sanitize_audit_context(
                    {
                        "targetEmail": updated_user.email,
                        "requirePasswordChange": updated_user.must_change_password,
                        "revokedSessions": revoked,
                    }
                ),
                now=now,
                conn=conn,
            )
            return updated_user.to_response()

    async def revoke_user_sessions(
        self, actor: AuthenticatedActor, user_id: str
    ) -> SessionRevocationResponse:
        parsed_id = _parse_user_uuid(user_id)
        now = self._now()
        async with self._auth_repo.transaction() as conn:
            target = await self._auth_repo.get_user_by_id(parsed_id, conn=conn)
            if target is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            revoked = await self._auth_repo.revoke_user_sessions(
                parsed_id, now=now, reason="admin_revoked", conn=conn
            )
            await self._audit_repo.insert_event(
                actor_user_id=str(actor.user.id),
                actor_email=actor.user.email,
                actor_type="user",
                event_type="user.sessions_revoked",
                target_resource_type="user",
                target_resource_id=str(target.id),
                outcome="success",
                context=sanitize_audit_context(
                    {"targetEmail": target.email, "revokedCount": revoked}
                ),
                now=now,
                conn=conn,
            )
            return SessionRevocationResponse(userId=target.id, revokedCount=revoked)

    async def list_audit_events(
        self,
        *,
        event_type: str | None = None,
        actor_user_id: str | None = None,
        outcome: AuditOutcome | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SecurityAuditEventListResponse:
        parsed_actor = _parse_user_uuid(actor_user_id) if actor_user_id else None
        items, total = await self._audit_repo.list_events(
            event_type=event_type,
            actor_user_id=parsed_actor,
            outcome=outcome,
            start_at=start_at,
            end_at=end_at,
            search_query=search_query,
            limit=limit,
            offset=offset,
        )
        return SecurityAuditEventListResponse(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def record_audit_best_effort(
        self,
        *,
        actor_user_id: str | None,
        actor_email: str | None,
        actor_type: AuditActorType,
        event_type: str,
        target_resource_type: str | None = None,
        target_resource_id: str | None = None,
        outcome: AuditOutcome = "success",
        context: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        """Persist best-effort security audit telemetry without disrupting primary operations."""
        if not self._settings.database_enabled:
            return
        try:
            await self._audit_repo.insert_event(
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                actor_type=actor_type,
                event_type=event_type,
                target_resource_type=target_resource_type,
                target_resource_id=target_resource_id,
                outcome=outcome,
                context=sanitize_audit_context(context),
                now=now or self._now(),
            )
        except (DatabaseError, Exception) as exc:
            logger.debug(
                "Best-effort security audit recording skipped (%s): %s",
                event_type,
                type(exc).__name__,
            )
