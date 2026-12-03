"""FastAPI dependencies for session authentication, CSRF protection, and RBAC enforcement."""

from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, Request, Response, status

from app.core.authz import has_permission
from app.core.config import Settings
from app.schemas.connections import ConnectionApiError
from app.services.auth_security import verify_csrf_token_pair
from app.services.auth_service import AuthenticatedActor, AuthService

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def get_settings_from_request(request: Request) -> Settings:
    """Resolve active Settings instance from FastAPI application state."""
    return request.app.state.settings


def get_auth_service(request: Request) -> AuthService:
    """Resolve AuthService from FastAPI application state."""
    return request.app.state.auth_service


def set_session_cookie(response: Response, settings: Settings, raw_token: str) -> None:
    """Set the HttpOnly session cookie with environment-appropriate security attributes."""
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=raw_token,
        max_age=settings.auth_session_absolute_lifetime_seconds,
        path=settings.auth_cookie_path,
        secure=settings.resolved_auth_cookie_secure,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    """Expire the HttpOnly session cookie."""
    response.delete_cookie(
        key=settings.auth_cookie_name,
        path=settings.auth_cookie_path,
        secure=settings.resolved_auth_cookie_secure,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
    )


def set_csrf_cookie(response: Response, settings: Settings, csrf_token: str) -> None:
    """Set the CSRF double-submit cookie."""
    response.set_cookie(
        key=settings.auth_csrf_cookie_name,
        value=csrf_token,
        max_age=settings.auth_session_absolute_lifetime_seconds,
        path=settings.auth_cookie_path,
        secure=settings.resolved_auth_cookie_secure,
        httponly=False,
        samesite=settings.auth_cookie_samesite,
    )


def _extract_origin_from_url(raw_url: str) -> str | None:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _is_origin_trusted(origin: str, trusted_origins: list[str]) -> bool:
    normalized = origin.strip().rstrip("/").lower()
    return any(normalized == t.strip().rstrip("/").lower() for t in trusted_origins)


async def verify_csrf_and_origin(
    request: Request,
    *,
    actor: AuthenticatedActor | None = None,
) -> None:
    """Validate trusted Origin/Referer and double-submit CSRF cookie+header on unsafe requests."""
    if request.method.upper() not in _UNSAFE_METHODS:
        return

    settings: Settings = request.app.state.settings
    auth_service: AuthService = request.app.state.auth_service

    origin_header = request.headers.get("origin")
    referer_header = request.headers.get("referer")
    trusted = settings.auth_trusted_origins

    if origin_header is not None:
        parsed_origin = _extract_origin_from_url(origin_header)
        if parsed_origin is None or not _is_origin_trusted(parsed_origin, trusted):
            await auth_service.record_audit_best_effort(
                actor_user_id=actor.user_id_str if actor else None,
                actor_email=actor.user.email if actor else None,
                actor_type="user" if actor else "anonymous",
                event_type="authz.denied",
                target_resource_type="route",
                target_resource_id=f"{request.method} {request.url.path}"[:128],
                outcome="denied",
                context={"reason": "untrusted_origin"},
            )
            raise ConnectionApiError(
                error_code="CSRF_ORIGIN_REJECTED",
                message="Request origin is not trusted.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
    elif referer_header is not None:
        parsed_ref = _extract_origin_from_url(referer_header)
        if parsed_ref is None or not _is_origin_trusted(parsed_ref, trusted):
            await auth_service.record_audit_best_effort(
                actor_user_id=actor.user_id_str if actor else None,
                actor_email=actor.user.email if actor else None,
                actor_type="user" if actor else "anonymous",
                event_type="authz.denied",
                target_resource_type="route",
                target_resource_id=f"{request.method} {request.url.path}"[:128],
                outcome="denied",
                context={"reason": "untrusted_referer"},
            )
            raise ConnectionApiError(
                error_code="CSRF_ORIGIN_REJECTED",
                message="Request referer origin is not trusted.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

    cookie_token = request.cookies.get(settings.auth_csrf_cookie_name)
    header_token = request.headers.get(settings.auth_csrf_header_name)
    if not verify_csrf_token_pair(cookie_token, header_token):
        await auth_service.record_audit_best_effort(
            actor_user_id=actor.user_id_str if actor else None,
            actor_email=actor.user.email if actor else None,
            actor_type="user" if actor else "anonymous",
            event_type="authz.denied",
            target_resource_type="route",
            target_resource_id=f"{request.method} {request.url.path}"[:128],
            outcome="denied",
            context={"reason": "csrf_token_mismatch"},
        )
        raise ConnectionApiError(
            error_code="CSRF_TOKEN_INVALID",
            message="Missing or invalid CSRF token.",
            http_status=status.HTTP_403_FORBIDDEN,
        )


async def verify_public_csrf(request: Request) -> None:
    """Dependency enforcing Origin + CSRF token validation on public state-changing endpoints."""
    await verify_csrf_and_origin(request, actor=None)


async def get_current_actor(request: Request) -> AuthenticatedActor:
    """Authenticate the current session cookie and enforce CSRF on unsafe methods."""
    settings: Settings = request.app.state.settings
    auth_service: AuthService = request.app.state.auth_service
    raw_token = request.cookies.get(settings.auth_cookie_name)
    actor = await auth_service.authenticate_session_token(raw_token)
    await verify_csrf_and_origin(request, actor=actor)
    return actor


def require_authenticated(
    *, allow_password_change_required: bool = False
) -> Callable[..., Coroutine[Any, Any, AuthenticatedActor]]:
    """Require an active authenticated user without requiring a specific admin/operator role."""

    async def _dependency(
        request: Request,
        actor: AuthenticatedActor = Depends(get_current_actor),  # noqa: B008
    ) -> AuthenticatedActor:
        if actor.user.must_change_password and not allow_password_change_required:
            raise ConnectionApiError(
                error_code="PASSWORD_CHANGE_REQUIRED",
                message="You must change your temporary password before continuing.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
        return actor

    return _dependency


def require_permission(
    permission: str,
    *,
    allow_password_change_required: bool = False,
) -> Callable[..., Coroutine[Any, Any, AuthenticatedActor]]:
    """Centralized RBAC authorization dependency enforcing explicit route permissions."""

    async def _dependency(
        request: Request,
        actor: AuthenticatedActor = Depends(get_current_actor),  # noqa: B008
    ) -> AuthenticatedActor:
        if actor.user.must_change_password and not allow_password_change_required:
            raise ConnectionApiError(
                error_code="PASSWORD_CHANGE_REQUIRED",
                message="You must change your temporary password before continuing.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        if not has_permission(actor.user.role, permission):
            auth_service: AuthService = request.app.state.auth_service
            await auth_service.record_audit_best_effort(
                actor_user_id=actor.user_id_str,
                actor_email=actor.user.email,
                actor_type="user",
                event_type="authz.denied",
                target_resource_type="route",
                target_resource_id=f"{request.method} {request.url.path}"[:128],
                outcome="denied",
                context={
                    "requiredPermission": permission,
                    "actorRole": actor.user.role,
                },
            )
            raise ConnectionApiError(
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
        return actor

    return _dependency
