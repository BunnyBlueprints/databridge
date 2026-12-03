import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  getRoleBadgeTone,
  getRoleDisplayLabel,
  sanitizeNextPath,
} from '../src/components/auth/authRouting.ts'
import {
  buildAuthenticatedFetchInit,
  getCsrfToken,
  registerUnauthorizedHandler,
  setCsrfToken,
} from '../src/services/apiClientUtils.ts'
import {
  AuthApiClientError,
  changeOwnPassword,
  createUser,
  disableUser,
  enableUser,
  getAuthStatus,
  getCurrentUser,
  listSecurityAuditEvents,
  listUsers,
  loginWithPassword,
  logoutSession,
  resetUserPassword,
  revokeUserSessions,
  updateUser,
} from '../src/services/authService.ts'
import { PERMISSIONS } from '../src/types/auth.ts'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webSrcDir = path.resolve(__dirname, '..', 'src')

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function getHeader(headers: HeadersInit | undefined, name: string): string | null {
  if (!headers) return null
  if (headers instanceof Headers) return headers.get(name)
  if (Array.isArray(headers)) {
    const found = headers.find(([k]) => k.toLowerCase() === name.toLowerCase())
    return found ? found[1] : null
  }
  const entry = Object.entries(headers).find(
    ([k]) => k.toLowerCase() === name.toLowerCase(),
  )
  return entry ? entry[1] : null
}

test('authService executes cookie+CSRF login, me, password change, and logout flows cleanly', async () => {
  setCsrfToken(null)
  const calls: Array<{
    url: string
    method: string
    credentials: RequestCredentials | undefined
    csrfHeader: string | null
    body?: string
  }> = []

  const sampleUser = {
    id: '11111111-1111-4111-8111-111111111111',
    email: 'admin@databridge.local',
    displayName: 'Site Admin',
    role: 'admin',
    status: 'active',
    mustChangePassword: false,
    createdAt: '2026-12-03T00:00:00Z',
    updatedAt: '2026-12-03T00:00:00Z',
  }

  const fetcher: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    calls.push({
      url,
      method: init?.method ?? 'GET',
      credentials: init?.credentials,
      csrfHeader: getHeader(init?.headers, 'X-CSRF-Token'),
      body: typeof init?.body === 'string' ? init.body : undefined,
    })

    if (url.endsWith('/api/v1/auth/csrf')) {
      return jsonResponse({ csrfToken: 'csrf-initial-1' })
    }
    if (url.endsWith('/api/v1/auth/login')) {
      return jsonResponse({
        user: sampleUser,
        permissions: [PERMISSIONS.USERS_MANAGE, PERMISSIONS.CONNECTIONS_MANAGE],
        session: null,
        csrfToken: 'csrf-rotated-2',
      })
    }
    if (url.endsWith('/api/v1/auth/status')) {
      return jsonResponse({
        initialized: true,
        authenticated: true,
        csrfToken: 'csrf-status-3',
      })
    }
    if (url.endsWith('/api/v1/auth/me')) {
      return jsonResponse({
        initialized: true,
        user: sampleUser,
        permissions: [PERMISSIONS.USERS_MANAGE],
        session: null,
        csrfToken: 'csrf-me-4',
      })
    }
    if (url.endsWith('/api/v1/auth/change-password')) {
      return jsonResponse({ ...sampleUser, mustChangePassword: false })
    }
    if (url.endsWith('/api/v1/auth/logout')) {
      return jsonResponse({ loggedOut: true })
    }
    throw new Error(`Unexpected URL ${url}`)
  }

  const loginRes = await loginWithPassword(
    'admin@databridge.local',
    'CorrectPassphrase!123',
    { fetcher },
  )
  assert.equal(loginRes.user.role, 'admin')
  assert.equal(getCsrfToken(), 'csrf-rotated-2')
  assert.equal(calls[0].url, '/api/v1/auth/csrf')
  assert.equal(calls[0].csrfHeader, null)
  assert.equal(calls[1].url, '/api/v1/auth/login')
  assert.equal(calls[1].method, 'POST')
  assert.equal(calls[1].credentials, 'include')
  assert.equal(calls[1].csrfHeader, 'csrf-initial-1')

  const statusRes = await getAuthStatus({ fetcher })
  assert.equal(statusRes.initialized, true)
  assert.equal(getCsrfToken(), 'csrf-status-3')

  const meRes = await getCurrentUser({ fetcher })
  assert.equal(meRes.user.email, 'admin@databridge.local')
  assert.equal(getCsrfToken(), 'csrf-me-4')

  await changeOwnPassword('CorrectPassphrase!123', 'NewerPassphrase!456', {
    fetcher,
  })
  assert.equal(calls[4].method, 'POST')
  assert.equal(calls[4].csrfHeader, 'csrf-me-4')

  await logoutSession({ fetcher })
  assert.equal(calls[5].method, 'POST')
  assert.equal(calls[5].csrfHeader, 'csrf-me-4')
  assert.equal(getCsrfToken(), null)
})

test('user administration and security audit service methods construct queries and enforce CSRF headers', async () => {
  setCsrfToken('csrf-admin-token')
  const calls: Array<{
    url: string
    method: string
    csrfHeader: string | null
    body?: string
  }> = []

  const userFixture = {
    id: '22222222-2222-4222-8222-222222222222',
    email: 'operator@databridge.local',
    displayName: 'Ops User',
    role: 'operator',
    status: 'active',
    mustChangePassword: true,
    createdAt: '2026-12-03T00:00:00Z',
    updatedAt: '2026-12-03T00:00:00Z',
  }

  const fetcher: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    calls.push({
      url,
      method: init?.method ?? 'GET',
      csrfHeader: getHeader(init?.headers, 'X-CSRF-Token'),
      body: typeof init?.body === 'string' ? init.body : undefined,
    })
    if (url.startsWith('/api/v1/users?')) {
      return jsonResponse({ items: [userFixture], total: 1, limit: 25, offset: 0 })
    }
    if (url === '/api/v1/users') {
      return jsonResponse(userFixture, 201)
    }
    if (url.endsWith('/revoke-sessions')) {
      return jsonResponse({ userId: userFixture.id, revokedCount: 2 })
    }
    if (url.startsWith('/api/v1/security/audit-events?')) {
      return jsonResponse({ items: [], total: 0, limit: 20, offset: 0 })
    }
    return jsonResponse(userFixture)
  }

  const listed = await listUsers(
    { q: 'ops', role: 'operator', status: 'active', limit: 25, offset: 0 },
    { fetcher },
  )
  assert.equal(listed.total, 1)
  assert.match(calls[0].url, /q=ops/)
  assert.match(calls[0].url, /role=operator/)
  assert.equal(calls[0].csrfHeader, null)

  await createUser(
    {
      email: 'operator@databridge.local',
      displayName: 'Ops User',
      password: 'TempPassphrase!123',
      role: 'operator',
      requirePasswordChange: true,
    },
    { fetcher },
  )
  assert.equal(calls[1].method, 'POST')
  assert.equal(calls[1].csrfHeader, 'csrf-admin-token')

  await updateUser(userFixture.id, { role: 'viewer' }, { fetcher })
  assert.equal(calls[2].method, 'PATCH')
  assert.equal(calls[2].csrfHeader, 'csrf-admin-token')

  await disableUser(userFixture.id, { fetcher })
  assert.equal(calls[3].method, 'POST')
  assert.ok(calls[3].url.endsWith('/disable'))

  await enableUser(userFixture.id, { fetcher })
  assert.ok(calls[4].url.endsWith('/enable'))

  await resetUserPassword(
    userFixture.id,
    { newPassword: 'ResetPassphrase!456', requirePasswordChange: true },
    { fetcher },
  )
  assert.ok(calls[5].url.endsWith('/reset-password'))

  const rev = await revokeUserSessions(userFixture.id, { fetcher })
  assert.equal(rev.revokedCount, 2)

  await listSecurityAuditEvents(
    { eventType: 'auth.login', outcome: 'failure', limit: 20, offset: 0 },
    { fetcher },
  )
  assert.match(calls[7].url, /eventType=auth\.login/)
  assert.match(calls[7].url, /outcome=failure/)
  assert.equal(calls[7].csrfHeader, null)
  setCsrfToken(null)
})

test('auth errors redact sensitive credentials and unauthorized handler skips public auth routes', async () => {
  setCsrfToken('csrf-err-test')
  let unauthorizedCount = 0
  registerUnauthorizedHandler(() => {
    unauthorizedCount += 1
  })

  try {
    const leakyPassword = 'SuperSecretPassword!987654321'
    await assert.rejects(
      async () => {
        await loginWithPassword('admin@databridge.local', leakyPassword, {
          fetcher: async () =>
            jsonResponse(
              {
                errorCode: 'AUTHENTICATION_FAILED',
                message: `Bad password ${leakyPassword}`,
              },
              401,
            ),
        })
      },
      (err: unknown) => {
        assert.ok(err instanceof AuthApiClientError)
        assert.equal(err.status, 401)
        assert.equal(err.errorCode, 'AUTHENTICATION_FAILED')
        assert.ok(!err.message.includes(leakyPassword))
        return true
      },
    )
    // /api/v1/auth/login 401 must NOT trigger session-expired redirect callback
    assert.equal(unauthorizedCount, 0)

    await assert.rejects(
      async () => {
        await listUsers(
          {},
          {
            fetcher: async () =>
              jsonResponse({ errorCode: 'UNAUTHORIZED', message: 'Expired' }, 401),
          },
        )
      },
      (err: unknown) => {
        assert.ok(err instanceof AuthApiClientError)
        assert.equal(err.status, 401)
        return true
      },
    )
    assert.equal(unauthorizedCount, 1)
  } finally {
    registerUnauthorizedHandler(null)
    setCsrfToken(null)
  }

  // buildAuthenticatedFetchInit sends credentials: 'include' and attaches X-CSRF-Token only for unsafe methods
  setCsrfToken('csrf-abc')
  const getInit = buildAuthenticatedFetchInit({ method: 'GET' })
  assert.equal(getInit.credentials, 'include')
  assert.equal(getHeader(getInit.headers, 'X-CSRF-Token'), null)

  const postInit = buildAuthenticatedFetchInit({ method: 'POST' })
  assert.equal(postInit.credentials, 'include')
  assert.equal(getHeader(postInit.headers, 'X-CSRF-Token'), 'csrf-abc')
  setCsrfToken(null)
})

test('sanitizeNextPath prevents open redirects and login loops, and role helpers map correctly', () => {
  assert.equal(sanitizeNextPath(null), '/')
  assert.equal(sanitizeNextPath(''), '/')
  assert.equal(sanitizeNextPath('https://evil.example/phish'), '/')
  assert.equal(sanitizeNextPath('//evil.example/phish'), '/')
  assert.equal(sanitizeNextPath('/\\evil.example'), '/')
  assert.equal(sanitizeNextPath('/login?next=/connections'), '/')
  assert.equal(sanitizeNextPath('/connections?filter=active'), '/connections?filter=active')
  assert.equal(sanitizeNextPath('/admin/users'), '/admin/users')

  assert.equal(getRoleDisplayLabel('admin'), 'Administrator')
  assert.equal(getRoleDisplayLabel('operator'), 'Operator')
  assert.equal(getRoleDisplayLabel('viewer'), 'Viewer')
  assert.equal(getRoleBadgeTone('admin'), 'emerald')
  assert.equal(getRoleBadgeTone('operator'), 'amber')
  assert.equal(getRoleBadgeTone('viewer'), 'zinc')
})

test('auth and admin frontend modules avoid browser storage, JWTs, eval, and mock fallback users', () => {
  const checkedFiles = [
    path.join(webSrcDir, 'types', 'auth.ts'),
    path.join(webSrcDir, 'services', 'apiClientUtils.ts'),
    path.join(webSrcDir, 'services', 'authService.ts'),
    path.join(webSrcDir, 'components', 'auth', 'AuthContext.tsx'),
    path.join(webSrcDir, 'components', 'auth', 'authRouting.ts'),
    path.join(webSrcDir, 'components', 'auth', 'ProtectedRoute.tsx'),
    path.join(webSrcDir, 'pages', 'LoginPage.tsx'),
    path.join(webSrcDir, 'pages', 'AccessDeniedPage.tsx'),
    path.join(webSrcDir, 'pages', 'ChangePasswordPage.tsx'),
    path.join(webSrcDir, 'pages', 'UserManagementPage.tsx'),
    path.join(webSrcDir, 'pages', 'SecurityAuditPage.tsx'),
  ]

  for (const filePath of checkedFiles) {
    const content = fs.readFileSync(filePath, 'utf8')
    assert.ok(!/localStorage|sessionStorage|indexedDB/i.test(content), `${filePath} uses browser storage`)
    assert.ok(!/\beval\s*\(|new Function\s*\(/i.test(content), `${filePath} uses dynamic eval`)
    assert.ok(!/Authorization:\s*[`'"]Bearer\b/i.test(content), `${filePath} uses Bearer tokens`)
    assert.ok(!/FALLBACK_USER|DEMO_ADMIN/i.test(content), `${filePath} uses mock demo users`)
  }
})
