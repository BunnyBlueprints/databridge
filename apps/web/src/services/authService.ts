import { buildApiUrl } from '../config/env.ts'
import type {
  AuditOutcome,
  AuthMeResponse,
  AuthStatusResponse,
  CreateUserPayload,
  LoginResponse,
  ResetPasswordPayload,
  SecurityAuditEventListResponse,
  SessionRevocationResponse,
  UpdateUserPayload,
  UserListResponse,
  UserRecord,
  UserRole,
  UserStatus,
} from '../types/auth.ts'
import {
  buildAuthenticatedFetchInit,
  getCsrfToken,
  isAbortError,
  isPlainRecord,
  normalizeApiErrorCode,
  notifyUnauthorizedIfNeeded,
  resolveTimeoutMs,
  sanitizeApiMessage,
  setCsrfToken,
} from './apiClientUtils.ts'

export const DEFAULT_AUTH_TIMEOUT_MS = 15_000

export interface AuthRequestOptions {
  timeoutMs?: number
  signal?: AbortSignal
  fetcher?: typeof fetch
  csrfToken?: string | null
}

export class AuthApiClientError extends Error {
  readonly status: number
  readonly errorCode: string
  readonly isAborted: boolean

  constructor(options: {
    status: number
    errorCode: string
    message: string
    isAborted?: boolean
  }) {
    super(options.message)
    this.name = 'AuthApiClientError'
    this.status = options.status
    this.errorCode = options.errorCode
    this.isAborted = Boolean(options.isAborted)
  }
}

function defaultErrorCode(httpStatus: number): string {
  if (httpStatus === 401) return 'AUTHENTICATION_FAILED'
  if (httpStatus === 403) return 'FORBIDDEN'
  if (httpStatus === 404) return 'USER_NOT_FOUND'
  if (httpStatus === 409) return 'CONFLICT'
  if (httpStatus === 429) return 'RATE_LIMITED'
  if (httpStatus === 400 || httpStatus === 422) return 'INVALID_REQUEST'
  if (httpStatus === 503) return 'DATABASE_UNAVAILABLE'
  return 'SERVER_ERROR'
}

function fallbackErrorMessage(httpStatus: number, errorCode: string): string {
  if (errorCode === 'RATE_LIMITED' || httpStatus === 429) {
    return 'Too many login attempts. Please wait before trying again.'
  }
  if (errorCode === 'LAST_ADMIN_PROTECTED') {
    return 'Cannot demote or disable the last active administrator.'
  }
  if (errorCode === 'DUPLICATE_USER_EMAIL') {
    return 'A user account with this email address already exists.'
  }
  if (errorCode === 'PASSWORD_CHANGE_REQUIRED') {
    return 'You must change your temporary password before continuing.'
  }
  if (errorCode === 'CSRF_TOKEN_INVALID' || errorCode === 'CSRF_ORIGIN_REJECTED') {
    return 'Security verification failed. Refresh the page and try again.'
  }
  if (httpStatus === 401) {
    return 'Invalid credentials or expired session.'
  }
  if (httpStatus === 403) {
    return 'You do not have permission to perform this action.'
  }
  if (httpStatus === 404) {
    return 'Requested user account could not be found.'
  }
  if (httpStatus === 503) {
    return 'Authentication service is currently unavailable.'
  }
  return 'Authentication request could not be completed.'
}

async function parseErrorAndThrow(
  response: Response,
  path: string,
  sensitiveValues: readonly string[],
): Promise<never> {
  notifyUnauthorizedIfNeeded(response.status, path)
  const defaultCode = defaultErrorCode(response.status)
  let rawBody: unknown
  try {
    rawBody = await response.json()
  } catch {
    rawBody = null
  }
  const record = isPlainRecord(rawBody) ? rawBody : null
  const errorCode = normalizeApiErrorCode(
    record?.errorCode ?? record?.code,
    defaultCode,
  )
  const message = sanitizeApiMessage(
    record?.message ?? record?.error,
    fallbackErrorMessage(response.status, errorCode),
    sensitiveValues,
  )
  throw new AuthApiClientError({
    status: response.status,
    errorCode,
    message,
  })
}

function extractSensitiveInputs(payload: unknown): string[] {
  if (!isPlainRecord(payload)) return []
  const values: string[] = []
  for (const key of ['password', 'currentPassword', 'newPassword']) {
    const val = payload[key]
    if (typeof val === 'string' && val.length >= 3) {
      values.push(val)
    }
  }
  return values
}

async function requestAuthJson<T>(
  path: string,
  init: { method: string; bodyPayload?: unknown },
  options: AuthRequestOptions = {},
): Promise<T> {
  const fetcher = options.fetcher ?? globalThis.fetch
  if (typeof fetcher !== 'function') {
    throw new AuthApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message: 'Unable to reach the backend authentication service.',
    })
  }
  if (options.signal?.aborted) {
    throw new AuthApiClientError({
      status: 0,
      errorCode: 'ABORTED',
      message: 'Request was cancelled.',
      isAborted: true,
    })
  }

  const timeoutMs = resolveTimeoutMs(options.timeoutMs, DEFAULT_AUTH_TIMEOUT_MS)
  const controller = new AbortController()
  let timedOut = false
  const timeoutId = globalThis.setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)

  const onExternalAbort = () => controller.abort()
  options.signal?.addEventListener('abort', onExternalAbort, { once: true })
  const sensitiveValues = extractSensitiveInputs(init.bodyPayload)

  try {
    const headers: Record<string, string> = {
      Accept: 'application/json',
    }
    const baseInit: RequestInit = {
      method: init.method,
      headers,
      signal: controller.signal,
    }
    if (init.bodyPayload !== undefined) {
      headers['Content-Type'] = 'application/json'
      baseInit.body = JSON.stringify(init.bodyPayload)
    }
    const fetchInit = buildAuthenticatedFetchInit(baseInit, options.csrfToken)
    const response = await fetcher(buildApiUrl(path), fetchInit)
    if (!response.ok) {
      await parseErrorAndThrow(response, path, sensitiveValues)
    }
    try {
      return (await response.json()) as T
    } catch {
      throw new AuthApiClientError({
        status: response.status,
        errorCode: 'SERVER_ERROR',
        message: 'Received an invalid JSON response from authentication API.',
      })
    }
  } catch (err) {
    if (err instanceof AuthApiClientError) {
      throw err
    }
    if (timedOut && !options.signal?.aborted) {
      throw new AuthApiClientError({
        status: 504,
        errorCode: 'TIMEOUT',
        message: 'Authentication request timed out.',
      })
    }
    if (isAbortError(err)) {
      throw new AuthApiClientError({
        status: 0,
        errorCode: 'ABORTED',
        message: 'Request was cancelled.',
        isAborted: true,
      })
    }
    throw new AuthApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message: 'Unable to connect to the DataBridge API.',
    })
  } finally {
    globalThis.clearTimeout(timeoutId)
    options.signal?.removeEventListener('abort', onExternalAbort)
  }
}

export async function getAuthStatus(
  options: AuthRequestOptions = {},
): Promise<AuthStatusResponse> {
  const res = await requestAuthJson<AuthStatusResponse>(
    '/api/v1/auth/status',
    { method: 'GET' },
    options,
  )
  setCsrfToken(res.csrfToken)
  return res
}

export async function fetchCsrfToken(
  options: AuthRequestOptions = {},
): Promise<string> {
  const res = await requestAuthJson<{ csrfToken: string }>(
    '/api/v1/auth/csrf',
    { method: 'GET' },
    options,
  )
  setCsrfToken(res.csrfToken)
  return res.csrfToken
}

export async function loginWithPassword(
  email: string,
  password: string,
  options: AuthRequestOptions = {},
): Promise<LoginResponse> {
  let csrf = options.csrfToken ?? getCsrfToken()
  if (!csrf) {
    csrf = await fetchCsrfToken(options)
  }
  const res = await requestAuthJson<LoginResponse>(
    '/api/v1/auth/login',
    { method: 'POST', bodyPayload: { email, password } },
    { ...options, csrfToken: csrf },
  )
  setCsrfToken(res.csrfToken)
  return res
}

export async function logoutSession(
  options: AuthRequestOptions = {},
): Promise<void> {
  try {
    await requestAuthJson<{ loggedOut: boolean }>(
      '/api/v1/auth/logout',
      { method: 'POST', bodyPayload: {} },
      options,
    )
  } finally {
    setCsrfToken(null)
  }
}

export async function getCurrentUser(
  options: AuthRequestOptions = {},
): Promise<AuthMeResponse> {
  const res = await requestAuthJson<AuthMeResponse>(
    '/api/v1/auth/me',
    { method: 'GET' },
    options,
  )
  setCsrfToken(res.csrfToken)
  return res
}

export async function changeOwnPassword(
  currentPassword: string,
  newPassword: string,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    '/api/v1/auth/change-password',
    {
      method: 'POST',
      bodyPayload: { currentPassword, newPassword },
    },
    options,
  )
}

export async function listUsers(
  params: {
    q?: string
    role?: UserRole
    status?: UserStatus
    limit?: number
    offset?: number
  } = {},
  options: AuthRequestOptions = {},
): Promise<UserListResponse> {
  const search = new URLSearchParams()
  if (params.q) search.set('q', params.q)
  if (params.role) search.set('role', params.role)
  if (params.status) search.set('status', params.status)
  if (typeof params.limit === 'number') search.set('limit', String(params.limit))
  if (typeof params.offset === 'number') search.set('offset', String(params.offset))
  const qs = search.toString()
  return requestAuthJson<UserListResponse>(
    qs ? `/api/v1/users?${qs}` : '/api/v1/users',
    { method: 'GET' },
    options,
  )
}

export async function createUser(
  payload: CreateUserPayload,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    '/api/v1/users',
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function updateUser(
  userId: string,
  payload: UpdateUserPayload,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    `/api/v1/users/${encodeURIComponent(userId)}`,
    { method: 'PATCH', bodyPayload: payload },
    options,
  )
}

export async function disableUser(
  userId: string,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    `/api/v1/users/${encodeURIComponent(userId)}/disable`,
    { method: 'POST', bodyPayload: {} },
    options,
  )
}

export async function enableUser(
  userId: string,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    `/api/v1/users/${encodeURIComponent(userId)}/enable`,
    { method: 'POST', bodyPayload: {} },
    options,
  )
}

export async function resetUserPassword(
  userId: string,
  payload: ResetPasswordPayload,
  options: AuthRequestOptions = {},
): Promise<UserRecord> {
  return requestAuthJson<UserRecord>(
    `/api/v1/users/${encodeURIComponent(userId)}/reset-password`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function revokeUserSessions(
  userId: string,
  options: AuthRequestOptions = {},
): Promise<SessionRevocationResponse> {
  return requestAuthJson<SessionRevocationResponse>(
    `/api/v1/users/${encodeURIComponent(userId)}/revoke-sessions`,
    { method: 'POST', bodyPayload: {} },
    options,
  )
}

export async function listSecurityAuditEvents(
  params: {
    eventType?: string
    actorUserId?: string
    outcome?: AuditOutcome
    startAt?: string
    endAt?: string
    q?: string
    limit?: number
    offset?: number
  } = {},
  options: AuthRequestOptions = {},
): Promise<SecurityAuditEventListResponse> {
  const search = new URLSearchParams()
  if (params.eventType) search.set('eventType', params.eventType)
  if (params.actorUserId) search.set('actorUserId', params.actorUserId)
  if (params.outcome) search.set('outcome', params.outcome)
  if (params.startAt) search.set('startAt', params.startAt)
  if (params.endAt) search.set('endAt', params.endAt)
  if (params.q) search.set('q', params.q)
  if (typeof params.limit === 'number') search.set('limit', String(params.limit))
  if (typeof params.offset === 'number') search.set('offset', String(params.offset))
  const qs = search.toString()
  return requestAuthJson<SecurityAuditEventListResponse>(
    qs ? `/api/v1/security/audit-events?${qs}` : '/api/v1/security/audit-events',
    { method: 'GET' },
    options,
  )
}
