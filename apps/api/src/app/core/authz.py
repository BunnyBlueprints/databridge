"""Centralized Role-Based Access Control (RBAC) permissions and policy mapping."""

from app.schemas.auth import UserRole

PERM_DASHBOARD_VIEW = "dashboard:view"
PERM_CONNECTIONS_READ = "connections:read"
PERM_CONNECTIONS_MANAGE = "connections:manage"
PERM_SCHEMAS_READ = "schemas:read"
PERM_SCHEMAS_DISCOVER = "schemas:discover"
PERM_MAPPINGS_READ = "mappings:read"
PERM_MAPPINGS_WRITE = "mappings:write"
PERM_PIPELINES_READ = "pipelines:read"
PERM_PIPELINES_WRITE = "pipelines:write"
PERM_CURSORS_RESET = "cursors:reset"
PERM_RUNS_READ = "runs:read"
PERM_RUNS_EXECUTE = "runs:execute"
PERM_RUNS_CANCEL = "runs:cancel"
PERM_RUNS_RECOVER = "runs:recover"
PERM_MONITORING_READ = "monitoring:read"
PERM_MONITORING_RETENTION = "monitoring:retention"
PERM_SCHEDULES_READ = "schedules:read"
PERM_SCHEDULES_WRITE = "schedules:write"
PERM_DIAGNOSTICS_READ = "diagnostics:read"
PERM_USERS_MANAGE = "users:manage"
PERM_SECURITY_AUDIT_READ = "security_audit:read"
PERM_AUTH_CHANGE_OWN_PASSWORD = "auth:change_own_password"  # noqa: S105

ALL_PERMISSIONS: frozenset[str] = frozenset(
    {
        PERM_DASHBOARD_VIEW,
        PERM_CONNECTIONS_READ,
        PERM_CONNECTIONS_MANAGE,
        PERM_SCHEMAS_READ,
        PERM_SCHEMAS_DISCOVER,
        PERM_MAPPINGS_READ,
        PERM_MAPPINGS_WRITE,
        PERM_PIPELINES_READ,
        PERM_PIPELINES_WRITE,
        PERM_CURSORS_RESET,
        PERM_RUNS_READ,
        PERM_RUNS_EXECUTE,
        PERM_RUNS_CANCEL,
        PERM_RUNS_RECOVER,
        PERM_MONITORING_READ,
        PERM_MONITORING_RETENTION,
        PERM_SCHEDULES_READ,
        PERM_SCHEDULES_WRITE,
        PERM_DIAGNOSTICS_READ,
        PERM_USERS_MANAGE,
        PERM_SECURITY_AUDIT_READ,
        PERM_AUTH_CHANGE_OWN_PASSWORD,
    }
)

_VIEWER_PERMISSIONS: frozenset[str] = frozenset(
    {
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
    }
)

_OPERATOR_PERMISSIONS: frozenset[str] = _VIEWER_PERMISSIONS | frozenset(
    {
        PERM_SCHEMAS_DISCOVER,
        PERM_MAPPINGS_WRITE,
        PERM_PIPELINES_WRITE,
        PERM_RUNS_EXECUTE,
        PERM_RUNS_CANCEL,
        PERM_SCHEDULES_WRITE,
    }
)

_ADMIN_PERMISSIONS: frozenset[str] = ALL_PERMISSIONS

ROLE_PERMISSIONS: dict[UserRole, frozenset[str]] = {
    "admin": _ADMIN_PERMISSIONS,
    "operator": _OPERATOR_PERMISSIONS,
    "viewer": _VIEWER_PERMISSIONS,
}


def has_permission(role: UserRole, permission: str) -> bool:
    """Return True if the role grants the given explicit permission."""
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def permissions_for_role(role: UserRole) -> list[str]:
    """Return deterministic sorted list of permissions granted to a role."""
    return sorted(ROLE_PERMISSIONS.get(role, frozenset()))
