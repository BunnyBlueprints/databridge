export type UserRole = 'admin' | 'operator' | 'viewer'
export type UserStatus = 'active' | 'disabled'
export type AuditOutcome = 'success' | 'failure' | 'denied'
export type AuditActorType = 'user' | 'system' | 'cli' | 'anonymous'

export const PERMISSIONS = {
  DASHBOARD_VIEW: 'dashboard:view',
  CONNECTIONS_READ: 'connections:read',
  CONNECTIONS_MANAGE: 'connections:manage',
  SCHEMAS_READ: 'schemas:read',
  SCHEMAS_DISCOVER: 'schemas:discover',
  MAPPINGS_READ: 'mappings:read',
  MAPPINGS_WRITE: 'mappings:write',
  PIPELINES_READ: 'pipelines:read',
  PIPELINES_WRITE: 'pipelines:write',
  CURSORS_RESET: 'cursors:reset',
  RUNS_READ: 'runs:read',
  RUNS_EXECUTE: 'runs:execute',
  RUNS_CANCEL: 'runs:cancel',
  RUNS_RECOVER: 'runs:recover',
  MONITORING_READ: 'monitoring:read',
  MONITORING_RETENTION: 'monitoring:retention',
  SCHEDULES_READ: 'schedules:read',
  SCHEDULES_WRITE: 'schedules:write',
  DIAGNOSTICS_READ: 'diagnostics:read',
  USERS_MANAGE: 'users:manage',
  SECURITY_AUDIT_READ: 'security_audit:read',
  AUTH_CHANGE_OWN_PASSWORD: 'auth:change_own_password',
} as const

export type Permission = (typeof PERMISSIONS)[keyof typeof PERMISSIONS]

export interface UserRecord {
  id: string
  email: string
  displayName: string
  role: UserRole
  status: UserStatus
  mustChangePassword: boolean
  passwordChangedAt?: string | null
  lastLoginAt?: string | null
  disabledAt?: string | null
  createdAt: string
  updatedAt: string
}

export interface AuthSessionInfo {
  id: string
  createdAt: string
  lastActivityAt: string
  idleExpiresAt: string
  absoluteExpiresAt: string
}

export interface AuthStatusResponse {
  initialized: boolean
  authenticated: boolean
  csrfToken: string
}

export interface AuthMeResponse {
  initialized: boolean
  user: UserRecord
  permissions: string[]
  session?: AuthSessionInfo | null
  csrfToken: string
}

export interface LoginResponse {
  user: UserRecord
  permissions: string[]
  session?: AuthSessionInfo | null
  csrfToken: string
}

export interface UserListResponse {
  items: UserRecord[]
  total: number
  limit: number
  offset: number
}

export interface CreateUserPayload {
  email: string
  displayName: string
  password: string
  role: UserRole
  requirePasswordChange?: boolean
}

export interface UpdateUserPayload {
  displayName?: string
  role?: UserRole
}

export interface ResetPasswordPayload {
  newPassword: string
  requirePasswordChange?: boolean
}

export interface SessionRevocationResponse {
  userId: string
  revokedCount: number
}

export interface SecurityAuditEventRecord {
  id: string
  actorUserId?: string | null
  actorEmail?: string | null
  actorType: AuditActorType
  eventType: string
  targetResourceType?: string | null
  targetResourceId?: string | null
  outcome: AuditOutcome
  context: Record<string, unknown>
  createdAt: string
}

export interface SecurityAuditEventListResponse {
  items: SecurityAuditEventRecord[]
  total: number
  limit: number
  offset: number
}
