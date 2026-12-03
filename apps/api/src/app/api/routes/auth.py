"""Authentication, user administration, and security audit API routes."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse

from app.api.dependencies.auth import (
    clear_session_cookie,
    get_auth_service,
    get_settings_from_request,
    require_authenticated,
    require_permission,
    set_csrf_cookie,
    set_session_cookie,
    verify_public_csrf,
)
from app.core.authz import (
    PERM_AUTH_CHANGE_OWN_PASSWORD,
    PERM_SECURITY_AUDIT_READ,
    PERM_USERS_MANAGE,
)
from app.core.config import Settings
from app.schemas.auth import (
    AuditOutcome,
    AuthMeResponse,
    AuthStatusResponse,
    ChangePasswordRequest,
    CreateUserRequest,
    CsrfTokenResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    ResetPasswordRequest,
    SecurityAuditEventListResponse,
    SessionRevocationResponse,
    UpdateUserRequest,
    UserListResponse,
    UserResponse,
    UserRole,
    UserStatus,
)
from app.schemas.connections import ApiErrorResponse
from app.services.auth_security import generate_csrf_token
from app.services.auth_service import AuthenticatedActor, AuthService

router = APIRouter(prefix="/api/v1", tags=["Authentication & Users"])


def _resolve_or_issue_csrf(request: Request, response: Response, settings: Settings) -> str:
    existing = request.cookies.get(settings.auth_csrf_cookie_name)
    if existing and len(existing.strip()) >= 16:
        return existing.strip()
    token = generate_csrf_token()
    set_csrf_cookie(response, settings, token)
    return token


@router.get(
    "/auth/csrf",
    response_model=CsrfTokenResponse,
    summary="Initialize or retrieve a CSRF protection token",
)
async def get_csrf_token(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
) -> CsrfTokenResponse:
    """Issue a double-submit CSRF cookie and return the token for SPA header attachment."""
    token = _resolve_or_issue_csrf(request, response, settings)
    return CsrfTokenResponse(csrfToken=token)


@router.get(
    "/auth/status",
    response_model=AuthStatusResponse,
    summary="Inspect administrator initialization status and bootstrap CSRF token",
)
async def get_auth_status(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> AuthStatusResponse:
    """Return initialization state and whether the caller holds a valid session."""
    csrf_token = _resolve_or_issue_csrf(request, response, settings)
    initialized = await auth_service.is_initialized()
    authenticated = False
    raw_token = request.cookies.get(settings.auth_cookie_name)
    if raw_token:
        try:
            await auth_service.authenticate_session_token(raw_token)
            authenticated = True
        except Exception:
            authenticated = False
    return AuthStatusResponse(
        initialized=initialized,
        authenticated=authenticated,
        csrfToken=csrf_token,
    )


@router.post(
    "/auth/login",
    response_model=LoginResponse,
    summary="Authenticate with email and password and establish a server-side session",
    responses={
        status.HTTP_200_OK: {"model": LoginResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ApiErrorResponse},
        status.HTTP_403_FORBIDDEN: {"model": ApiErrorResponse},
        status.HTTP_429_TOO_MANY_REQUESTS: {"model": ApiErrorResponse},
    },
)
async def login(
    payload: LoginRequest,
    request: Request,
    _csrf: None = Depends(verify_public_csrf),  # noqa: B008
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> JSONResponse:
    """Verify credentials, rotate session + CSRF tokens, and set HttpOnly session cookie."""
    login_result, raw_session_token = await auth_service.login(payload, request=request)
    new_csrf_token = generate_csrf_token()
    login_result.csrfToken = new_csrf_token
    resp = JSONResponse(
        status_code=status.HTTP_200_OK,
        content=login_result.model_dump(mode="json"),
    )
    set_session_cookie(resp, settings, raw_session_token)
    set_csrf_cookie(resp, settings, new_csrf_token)
    return resp


_AUTH_PWD_CHANGE_DEP = require_authenticated(allow_password_change_required=True)
_PERM_PWD_CHANGE_DEP = require_permission(
    PERM_AUTH_CHANGE_OWN_PASSWORD, allow_password_change_required=True
)


@router.post(
    "/auth/logout",
    response_model=LogoutResponse,
    summary="Revoke the active server-side session and clear session cookies",
)
async def logout(
    request: Request,
    response: Response,
    actor: AuthenticatedActor = Depends(_AUTH_PWD_CHANGE_DEP),  # noqa: B008
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> LogoutResponse:
    """Invalidate the caller's server-side session and clear cookies."""
    raw_token = request.cookies.get(settings.auth_cookie_name)
    await auth_service.logout(actor, raw_token=raw_token)
    clear_session_cookie(response, settings)
    set_csrf_cookie(response, settings, generate_csrf_token())
    return LogoutResponse(loggedOut=True)


@router.get(
    "/auth/me",
    response_model=AuthMeResponse,
    summary="Retrieve the current authenticated user, permissions, and session state",
)
async def get_current_user_me(
    request: Request,
    response: Response,
    actor: AuthenticatedActor = Depends(_AUTH_PWD_CHANGE_DEP),  # noqa: B008
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> AuthMeResponse:
    """Return the authenticated user's profile, RBAC permissions, and active session info."""
    csrf_token = _resolve_or_issue_csrf(request, response, settings)
    return await auth_service.build_me_response(actor, csrf_token=csrf_token)


@router.post(
    "/auth/change-password",
    response_model=UserResponse,
    summary="Change the current authenticated user's password",
)
async def change_own_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    actor: AuthenticatedActor = Depends(_PERM_PWD_CHANGE_DEP),  # noqa: B008
    settings: Settings = Depends(get_settings_from_request),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Update the authenticated user's password and rotate session tokens."""
    updated_user, rotated_session_token = await auth_service.change_own_password(
        actor, payload, request=request
    )
    if rotated_session_token is not None:
        set_session_cookie(response, settings, rotated_session_token)
    return updated_user


@router.get(
    "/users",
    response_model=UserListResponse,
    summary="List user accounts (admin only)",
)
async def list_users(
    q: Annotated[str | None, Query(max_length=120)] = None,
    role: UserRole | None = None,
    status_filter: Annotated[UserStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserListResponse:
    """List user accounts with optional search, role, and status filters."""
    return await auth_service.list_users(
        search_query=q,
        role=role,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/users",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new user account (admin only)",
)
async def create_user(
    payload: CreateUserRequest,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Provision a user account with Argon2id password hash and explicit role."""
    return await auth_service.create_user(actor, payload)


@router.get(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Get a user account by ID (admin only)",
)
async def get_user(
    user_id: str,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Return one user's non-secret account profile."""
    return await auth_service.get_user(user_id)


@router.patch(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Update a user's display name or role (admin only)",
)
async def update_user(
    user_id: str,
    payload: UpdateUserRequest,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Update display name or role with concurrency-safe last-administrator protection."""
    return await auth_service.update_user(actor, user_id, payload)


@router.post(
    "/users/{user_id}/disable",
    response_model=UserResponse,
    summary="Disable a user account and revoke all active sessions (admin only)",
)
async def disable_user(
    user_id: str,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Disable a user account while preserving audit history and protecting the last admin."""
    return await auth_service.disable_user(actor, user_id)


@router.post(
    "/users/{user_id}/enable",
    response_model=UserResponse,
    summary="Re-enable a disabled user account (admin only)",
)
async def enable_user(
    user_id: str,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Re-enable a disabled user account."""
    return await auth_service.enable_user(actor, user_id)


@router.post(
    "/users/{user_id}/reset-password",
    response_model=UserResponse,
    summary="Reset a user's password and revoke active sessions (admin only)",
)
async def reset_user_password(
    user_id: str,
    payload: ResetPasswordRequest,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> UserResponse:
    """Set a new password for a user, revoke active sessions, and set password change flag."""
    return await auth_service.reset_user_password(actor, user_id, payload)


@router.post(
    "/users/{user_id}/revoke-sessions",
    response_model=SessionRevocationResponse,
    summary="Revoke all active sessions for a user (admin only)",
)
async def revoke_user_sessions(
    user_id: str,
    actor: AuthenticatedActor = Depends(require_permission(PERM_USERS_MANAGE)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> SessionRevocationResponse:
    """Invalidate all active server-side sessions belonging to the target user."""
    return await auth_service.revoke_user_sessions(actor, user_id)


@router.get(
    "/security/audit-events",
    response_model=SecurityAuditEventListResponse,
    summary="Query security audit events (admin only)",
)
async def list_security_audit_events(
    event_type: Annotated[str | None, Query(alias="eventType", max_length=64)] = None,
    actor_user_id: Annotated[str | None, Query(alias="actorUserId")] = None,
    outcome: AuditOutcome | None = None,
    start_at: Annotated[datetime | None, Query(alias="startAt")] = None,
    end_at: Annotated[datetime | None, Query(alias="endAt")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _actor: AuthenticatedActor = Depends(require_permission(PERM_SECURITY_AUDIT_READ)),  # noqa: B008
    auth_service: AuthService = Depends(get_auth_service),  # noqa: B008
) -> SecurityAuditEventListResponse:
    """Return bounded, sanitized security audit records."""
    return await auth_service.list_audit_events(
        event_type=event_type,
        actor_user_id=actor_user_id,
        outcome=outcome,
        start_at=start_at,
        end_at=end_at,
        search_query=q,
        limit=limit,
        offset=offset,
    )
