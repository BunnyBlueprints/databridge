"""Pydantic schemas for authentication, user administration, and security auditing."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

UserRole = Literal["admin", "operator", "viewer"]
UserStatus = Literal["active", "disabled"]
AuditOutcome = Literal["success", "failure", "denied"]
AuditActorType = Literal["user", "system", "cli", "anonymous"]


class UserResponse(BaseModel):
    """Secret-free user account representation."""

    id: UUID
    email: str
    displayName: str
    role: UserRole
    status: UserStatus
    mustChangePassword: bool
    passwordChangedAt: datetime | None = None
    lastLoginAt: datetime | None = None
    disabledAt: datetime | None = None
    createdAt: datetime
    updatedAt: datetime


class UserListResponse(BaseModel):
    """Paginated user list response."""

    items: list[UserResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class CreateUserRequest(BaseModel):
    """Administrator request to provision a new user account."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    displayName: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=1024)
    role: UserRole
    requirePasswordChange: bool = False


class UpdateUserRequest(BaseModel):
    """Administrator request to update display name and/or role."""

    model_config = ConfigDict(extra="forbid")

    displayName: str | None = Field(default=None, min_length=1, max_length=120)
    role: UserRole | None = None

    @model_validator(mode="after")
    def _require_non_empty_update(self) -> "UpdateUserRequest":
        if self.displayName is None and self.role is None:
            raise ValueError("At least one updatable field (displayName or role) must be provided.")
        return self


class ResetPasswordRequest(BaseModel):
    """Administrator request to reset a user's password and revoke existing sessions."""

    model_config = ConfigDict(extra="forbid")

    newPassword: str = Field(min_length=1, max_length=1024)
    requirePasswordChange: bool = True


class LoginRequest(BaseModel):
    """Email and password login request."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class ChangePasswordRequest(BaseModel):
    """Authenticated user's own password change request."""

    model_config = ConfigDict(extra="forbid")

    currentPassword: str = Field(min_length=1, max_length=1024)
    newPassword: str = Field(min_length=1, max_length=1024)


class AuthenticatedSessionInfo(BaseModel):
    """Sanitized metadata for the active server-side session (never includes token)."""

    id: UUID
    createdAt: datetime
    lastActivityAt: datetime
    idleExpiresAt: datetime
    absoluteExpiresAt: datetime


class AuthStatusResponse(BaseModel):
    """Public initialization and CSRF bootstrap state."""

    initialized: bool
    authenticated: bool
    csrfToken: str


class CsrfTokenResponse(BaseModel):
    """CSRF token initialization response."""

    csrfToken: str


class AuthMeResponse(BaseModel):
    """Current authenticated user, permissions, and session metadata."""

    initialized: bool
    user: UserResponse
    permissions: list[str]
    session: AuthenticatedSessionInfo | None = None
    csrfToken: str


class LoginResponse(BaseModel):
    """Successful login response."""

    user: UserResponse
    permissions: list[str]
    session: AuthenticatedSessionInfo | None = None
    csrfToken: str


class LogoutResponse(BaseModel):
    """Successful logout response."""

    loggedOut: bool = True


class SessionRevocationResponse(BaseModel):
    """Administrative session revocation summary."""

    userId: UUID
    revokedCount: int = Field(ge=0)


class SecurityAuditEventResponse(BaseModel):
    """Sanitized security audit event record."""

    id: UUID
    actorUserId: UUID | None = None
    actorEmail: str | None = None
    actorType: AuditActorType
    eventType: str
    targetResourceType: str | None = None
    targetResourceId: str | None = None
    outcome: AuditOutcome
    context: dict[str, Any] = Field(default_factory=dict)
    createdAt: datetime


class SecurityAuditEventListResponse(BaseModel):
    """Paginated security audit event list."""

    items: list[SecurityAuditEventResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
