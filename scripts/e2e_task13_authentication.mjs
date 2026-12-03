import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import { homedir } from 'node:os'
import { join } from 'node:path'

const require = createRequire(import.meta.url)

function loadChromium() {
  if (process.env.PLAYWRIGHT_PATH) {
    return require(process.env.PLAYWRIGHT_PATH).chromium
  }
  try {
    return require('playwright').chromium
  } catch {
    const npxRoot = join(homedir(), '.npm', '_npx')
    if (existsSync(npxRoot)) {
      for (const entry of readdirSync(npxRoot)) {
        const candidate = join(npxRoot, entry, 'node_modules', 'playwright')
        if (existsSync(candidate)) {
          return require(candidate).chromium
        }
      }
    }
    throw new Error('Playwright package not found. Install playwright or set PLAYWRIGHT_PATH.')
  }
}

const chromium = loadChromium()

const API_BASE = process.env.E2E_API_BASE
const WEB_BASE = process.env.E2E_WEB_BASE
const DB_URL = process.env.E2E_DB_URL
const PG_HOST = process.env.E2E_PG_HOST || '127.0.0.1'
const PG_PORT = Number(process.env.E2E_PG_PORT || '55447')
const PG_DB = process.env.E2E_PG_DB || 'databridge'
const PG_USER = process.env.E2E_PG_USER || 'databridge'
const PG_PASS = process.env.E2E_PG_PASS || 'test_db_pw'
const SRC_SCHEMA = process.env.E2E_SRC_SCHEMA
const DST_SCHEMA = process.env.E2E_DST_SCHEMA
const PSQL_BIN = process.env.E2E_PSQL_BIN || 'psql'
const API_DIR = process.env.E2E_API_DIR
const API_PYTHON = process.env.E2E_API_PYTHON

function psqlScalar(sqlText) {
  return execFileSync(PSQL_BIN, [DB_URL, '-At', '-c', sqlText], {
    encoding: 'utf8',
  }).trim()
}

function psqlExec(sqlText) {
  execFileSync(PSQL_BIN, [DB_URL, '-c', sqlText], { encoding: 'utf8' })
}

async function waitFor(fn, label, timeoutMs = 25000, intervalMs = 400) {
  const start = Date.now()
  let lastErr = null
  while (Date.now() - start < timeoutMs) {
    try {
      const val = await fn()
      if (val) return val
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, intervalMs))
  }
  throw new Error(
    `Timed out waiting for ${label}${lastErr ? `: ${lastErr.message}` : ''}`,
  )
}

async function authedPageApi(page, path, method = 'GET', body = undefined) {
  return page.evaluate(
    async ({ url, method, body }) => {
      const csrfCookie = document.cookie
        .split(';')
        .map((p) => p.trim())
        .find((p) => p.startsWith('databridge_csrf='))
      const csrfToken = csrfCookie
        ? decodeURIComponent(csrfCookie.slice('databridge_csrf='.length))
        : ''
      const headers = { Accept: 'application/json' }
      if (body !== undefined) headers['Content-Type'] = 'application/json'
      if (method !== 'GET' && csrfToken) headers['X-CSRF-Token'] = csrfToken
      const res = await fetch(url, {
        method,
        headers,
        credentials: 'include',
        body: body !== undefined ? JSON.stringify(body) : undefined,
      })
      const text = await res.text()
      let data = null
      try {
        data = JSON.parse(text)
      } catch {
        data = text
      }
      return { status: res.status, data }
    },
    { url: `${API_BASE}${path}`, method, body },
  )
}

async function assertNoBrowserStorageTokens(page) {
  const storageDump = await page.evaluate(async () => {
    const lsKeys = Object.keys(window.localStorage)
    const ssKeys = Object.keys(window.sessionStorage)
    const docCookie = document.cookie
    let idbNames = []
    if (window.indexedDB && typeof window.indexedDB.databases === 'function') {
      try {
        const dbs = await window.indexedDB.databases()
        idbNames = dbs.map((d) => d.name).filter(Boolean)
      } catch {
        idbNames = []
      }
    }
    return { lsKeys, ssKeys, docCookie, idbNames }
  })
  assert.equal(storageDump.lsKeys.length, 0, `localStorage keys found: ${storageDump.lsKeys}`)
  assert.equal(storageDump.ssKeys.length, 0, `sessionStorage keys found: ${storageDump.ssKeys}`)
  assert.equal(storageDump.idbNames.length, 0, `indexedDB DBs found: ${storageDump.idbNames}`)
  assert.ok(
    !storageDump.docCookie.includes('databridge_session='),
    'HttpOnly session cookie must never be exposed in document.cookie',
  )
}

function attachErrorCollectors(page, state) {
  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      if (state.allowAuthConsole) return
      state.consoleErrors.push(msg.text())
    }
  })
  page.on('pageerror', (err) => {
    state.pageErrors.push(String(err))
  })
  page.on('response', (res) => {
    const status = res.status()
    if (status >= 500) {
      state.serverErrors.push(`${status} ${res.url()}`)
    }
  })
}

async function run() {
  assert(
    API_BASE && WEB_BASE && DB_URL && SRC_SCHEMA && DST_SCHEMA && API_DIR && API_PYTHON,
    'Missing required Task 13 E2E env vars',
  )

  const ADMIN_EMAIL = 'admin@databridge.local'
  const ADMIN_PASS = 'AdminE2EPassphrase!123'
  const OP_EMAIL = 'operator@databridge.local'
  const OP_TEMP_PASS = 'TempOpPassphrase!123'
  const OP_NEW_PASS = 'UpdatedOpPassphrase!456'
  const OP_RESET_PASS = 'ResetOpPassphrase!789'
  const VIEWER_EMAIL = 'viewer@databridge.local'
  const VIEWER_PASS = 'ViewerE2EPassphrase!123'

  const browser = await chromium.launch({ headless: true })
  const collectorState = {
    allowAuthConsole: false,
    consoleErrors: [],
    pageErrors: [],
    serverErrors: [],
  }

  try {
    // 1. Unauthenticated protected route redirects cleanly + shows Admin Initialization Required
    const adminCtx = await browser.newContext()
    const adminPage = await adminCtx.newPage()
    attachErrorCollectors(adminPage, collectorState)

    collectorState.allowAuthConsole = true
    await adminPage.goto(`${WEB_BASE}/connections`, { waitUntil: 'domcontentloaded' })
    await adminPage.waitForURL(/\/login\?next=%2Fconnections/)
    await adminPage.waitForSelector('text=Administrator Initialization Required')
    await assertNoBrowserStorageTokens(adminPage)

    // 2. Bootstrap initial administrator via CLI (no default credentials)
    const cliOut = execFileSync(
      API_PYTHON,
      [
        '-m',
        'app.cli.users',
        'create-admin',
        '--email',
        ADMIN_EMAIL,
        '--display-name',
        'E2E Site Admin',
        '--password-stdin',
      ],
      {
        cwd: API_DIR,
        env: process.env,
        input: `${ADMIN_PASS}\n`,
        encoding: 'utf8',
      },
    )
    assert.ok(cliOut.includes('Created administrator account'))

    // Re-check setup status in UI -> banner clears cleanly
    await adminPage.getByRole('button', { name: 'Check Setup Status' }).click()
    await adminPage.waitForSelector('text=Administrator Initialization Required', {
      state: 'detached',
    })

    // 3. Invalid login shows generic error without email enumeration
    await adminPage.fill('#login-email', ADMIN_EMAIL)
    await adminPage.fill('#login-password', 'CompletelyWrongPass!999')
    await adminPage.getByRole('button', { name: 'Sign In' }).click()
    await adminPage.waitForSelector('text=Invalid email or password.')
    collectorState.allowAuthConsole = false

    // 4. Valid Admin login redirects directly to ?next=/connections and sets HttpOnly cookie
    await adminPage.fill('#login-password', ADMIN_PASS)
    await adminPage.getByRole('button', { name: 'Sign In' }).click()
    await adminPage.waitForURL(`${WEB_BASE}/connections`)
    await adminPage.waitForSelector('h1:has-text("Connections")')
    await assertNoBrowserStorageTokens(adminPage)

    // Verify HttpOnly flag on session cookie directly via Playwright context.cookies()
    const cookies = await adminCtx.cookies()
    const sessCookie = cookies.find((c) => c.name === 'databridge_session')
    assert.ok(sessCookie && sessCookie.httpOnly === true, 'Expected HttpOnly databridge_session cookie')
    const csrfCookie = cookies.find((c) => c.name === 'databridge_csrf')
    assert.ok(csrfCookie && csrfCookie.httpOnly === false, 'Expected databridge_csrf cookie')

    // 5. Admin creates Operator (mustChangePassword=true) & Viewer via UI (/admin/users)
    await adminPage.getByRole('link', { name: 'Users' }).click()
    await adminPage.waitForURL(`${WEB_BASE}/admin/users`)
    await adminPage.waitForSelector('h1:has-text("User Administration")')

    await adminPage.getByRole('button', { name: 'Create User' }).click()
    await adminPage.fill('#cu-email', OP_EMAIL)
    await adminPage.fill('#cu-name', 'E2E Operator')
    await adminPage.selectOption('#cu-role', 'operator')
    await adminPage.fill('#cu-password', OP_TEMP_PASS)
    await adminPage.getByRole('button', { name: 'Create Account' }).click()
    await adminPage.waitForSelector(`text=${OP_EMAIL}`)

    await adminPage.getByRole('button', { name: 'Create User' }).click()
    await adminPage.fill('#cu-email', VIEWER_EMAIL)
    await adminPage.fill('#cu-name', 'E2E Viewer')
    await adminPage.selectOption('#cu-role', 'viewer')
    await adminPage.fill('#cu-password', VIEWER_PASS)
    // Uncheck requirePasswordChange for viewer so viewer logs straight into Dashboard
    const reqChangeCheckbox = adminPage.locator('label:has-text("Require password change on first login") input[type="checkbox"]')
    if (await reqChangeCheckbox.isChecked()) {
      await reqChangeCheckbox.uncheck()
    }
    await adminPage.getByRole('button', { name: 'Create Account' }).click()
    await adminPage.waitForSelector(`text=${VIEWER_EMAIL}`)

    // Admin provisions PG Source & Destination Connections via authenticated browser fetch
    const srcConnRes = await authedPageApi(adminPage, '/api/v1/connections', 'POST', {
      name: 'E2E13 Source PG',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
    assert.equal(srcConnRes.status, 201)
    const dstConnRes = await authedPageApi(adminPage, '/api/v1/connections', 'POST', {
      name: 'E2E13 Dest PG',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
    assert.equal(dstConnRes.status, 201)

    // 6. Operator logs in cleanly in separate incognito context -> forced password change
    const opCtx = await browser.newContext()
    const opPage = await opCtx.newPage()
    attachErrorCollectors(opPage, collectorState)

    await opPage.goto(`${WEB_BASE}/login`, { waitUntil: 'domcontentloaded' })
    await opPage.fill('#login-email', OP_EMAIL)
    await opPage.fill('#login-password', OP_TEMP_PASS)
    await opPage.getByRole('button', { name: 'Sign In' }).click()
    await opPage.waitForURL(`${WEB_BASE}/change-password`)
    await opPage.waitForSelector('text=Password Change Required')

    await opPage.fill('#cp-current-password', OP_TEMP_PASS)
    await opPage.fill('#cp-new-password', OP_NEW_PASS)
    await opPage.fill('#cp-confirm-password', OP_NEW_PASS)
    await opPage.getByRole('button', { name: 'Update Password' }).click()
    await opPage.waitForURL(`${WEB_BASE}/`)
    await opPage.waitForSelector('h1:has-text("Overview")')
    await assertNoBrowserStorageTokens(opPage)

    // Operator navigation must hide Admin items and direct URLs render Access Denied
    assert.equal(await opPage.locator('a[href="/admin/users"]').count(), 0)
    assert.equal(await opPage.locator('a[href="/admin/audit"]').count(), 0)
    await opPage.goto(`${WEB_BASE}/admin/users`, { waitUntil: 'domcontentloaded' })
    await opPage.waitForSelector('h1:has-text("Access Denied")')

    // Operator direct backend API RBAC checks (must return 403 on admin endpoints)
    collectorState.allowAuthConsole = true
    assert.equal((await authedPageApi(opPage, '/api/v1/users', 'GET')).status, 403)
    assert.equal(
      (await authedPageApi(opPage, '/api/v1/security/audit-events', 'GET')).status,
      403,
    )
    assert.equal(
      (
        await authedPageApi(opPage, '/api/v1/connections', 'POST', {
          name: 'Blocked Op Conn',
          connectorType: 'CSV',
          config: { fileName: 'x.csv' },
        })
      ).status,
      403,
    )
    collectorState.allowAuthConsole = false

    // Operator discovers schemas, creates mapping & pipeline, validates, and runs sync
    assert.equal(
      (
        await authedPageApi(opPage, `/api/v1/connections/${srcConnRes.data.id}/discover`, 'POST', {
          options: { includeSchemas: [SRC_SCHEMA] },
        })
      ).status,
      200,
    )
    assert.equal(
      (
        await authedPageApi(opPage, `/api/v1/connections/${dstConnRes.data.id}/discover`, 'POST', {
          options: { includeSchemas: [DST_SCHEMA] },
        })
      ).status,
      200,
    )
    const mapRes = await authedPageApi(opPage, '/api/v1/mappings', 'POST', {
      name: 'E2E13 Orders Map',
      sourceConnectionId: srcConnRes.data.id,
      sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
      destinationConnectionId: dstConnRes.data.id,
      destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
      rules: [
        { mappingType: 'direct', sourceFieldPath: 'id', destinationFieldPath: 'id', ordinalPosition: 1 },
        {
          mappingType: 'direct',
          sourceFieldPath: 'customer_email',
          destinationFieldPath: 'customer_email',
          ordinalPosition: 2,
        },
        {
          mappingType: 'direct',
          sourceFieldPath: 'total_cents',
          destinationFieldPath: 'total_cents',
          ordinalPosition: 3,
        },
      ],
    })
    assert.equal(mapRes.status, 201)
    assert.equal((await authedPageApi(opPage, `/api/v1/mappings/${mapRes.data.id}/validate`, 'POST', {})).status, 200)

    const pipeRes = await authedPageApi(opPage, '/api/v1/pipelines', 'POST', {
      name: 'E2E13 Orders Pipe',
      sourceConnectionId: srcConnRes.data.id,
      sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
      destinationConnectionId: dstConnRes.data.id,
      destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
      mappingId: mapRes.data.id,
      syncMode: 'incremental',
      syncConfig: { batchSize: 50, cursorStrategy: 'monotonic_id', cursorFieldPath: 'id' },
      writeStrategy: 'upsert',
      writeConfig: { conflictKeyFields: ['id'], commitPerBatch: true },
    })
    assert.equal(pipeRes.status, 201)
    assert.equal((await authedPageApi(opPage, `/api/v1/pipelines/${pipeRes.data.id}/validate`, 'POST', {})).status, 200)

    // Operator runs sync and configures schedule, then logs out cleanly
    const runRes = await authedPageApi(opPage, `/api/v1/pipelines/${pipeRes.data.id}/runs`, 'POST', {
      waitForCompletion: true,
    })
    assert.equal(runRes.status, 202)
    assert.equal(runRes.data.status, 'completed')
    assert.equal(runRes.data.initiatedByEmail, OP_EMAIL)
    assert.equal(psqlScalar(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst`), '2')

    const schedRes = await authedPageApi(opPage, `/api/v1/pipelines/${pipeRes.data.id}/schedule`, 'POST', {
      scheduleType: 'interval',
      intervalValue: 1,
      intervalUnit: 'minutes',
      timezone: 'UTC',
      isEnabled: true,
      misfirePolicy: 'run_once_if_missed',
    })
    assert.equal(schedRes.status, 201)

    // Verify Run Detail view shows initiator attribution cleanly
    await opPage.goto(`${WEB_BASE}/runs/${runRes.data.id}`, { waitUntil: 'domcontentloaded' })
    await opPage.waitForSelector(`text=${OP_EMAIL}`)

    // Operator signs out via UI; scheduled job MUST still fire with zero operator sessions!
    await opPage.getByRole('button', { name: 'Sign out' }).click()
    await opPage.waitForURL(/\/login/)
    await opCtx.close()

    psqlExec(`INSERT INTO ${SRC_SCHEMA}.orders_src (id, customer_email, total_cents) VALUES (3, 'carol@example.com', 300);`)
    psqlExec(`UPDATE pipeline_schedules SET next_run_at = NOW() - interval '2 seconds' WHERE pipeline_id = '${pipeRes.data.id}';`)

    await waitFor(
      async () => psqlScalar(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst`) === '3',
      'background scheduled run syncing row 3 after operator logout',
      15000,
      300,
    )

    // 7. Viewer logs in -> sees real synced data read-only, hidden write buttons, 403 on direct API
    const viewerCtx = await browser.newContext()
    const viewerPage = await viewerCtx.newPage()
    attachErrorCollectors(viewerPage, collectorState)

    await viewerPage.goto(`${WEB_BASE}/login`, { waitUntil: 'domcontentloaded' })
    await viewerPage.fill('#login-email', VIEWER_EMAIL)
    await viewerPage.fill('#login-password', VIEWER_PASS)
    await viewerPage.getByRole('button', { name: 'Sign In' }).click()
    await viewerPage.waitForURL(`${WEB_BASE}/`)
    await viewerPage.waitForSelector('h1:has-text("Overview")')
    await assertNoBrowserStorageTokens(viewerPage)

    await viewerPage.goto(`${WEB_BASE}/connections`, { waitUntil: 'domcontentloaded' })
    await viewerPage.waitForSelector('text=E2E13 Source PG')
    assert.equal(await viewerPage.getByRole('button', { name: 'Add Connection' }).count(), 0)

    await viewerPage.goto(`${WEB_BASE}/pipelines`, { waitUntil: 'domcontentloaded' })
    await viewerPage.waitForSelector('text=E2E13 Orders Pipe')
    assert.equal(await viewerPage.getByRole('button', { name: 'New Pipeline' }).count(), 0)
    assert.equal(await viewerPage.getByRole('button', { name: 'Run' }).count(), 0)

    await viewerPage.goto(`${WEB_BASE}/admin/audit`, { waitUntil: 'domcontentloaded' })
    await viewerPage.waitForSelector('h1:has-text("Access Denied")')

    collectorState.allowAuthConsole = true
    assert.equal(
      (await authedPageApi(viewerPage, `/api/v1/pipelines/${pipeRes.data.id}/runs`, 'POST', {})).status,
      403,
    )
    assert.equal(
      (await authedPageApi(viewerPage, `/api/v1/connections/${srcConnRes.data.id}/discover`, 'POST', {})).status,
      403,
    )

    // 8. Admin disables Viewer in UI -> Viewer's live session is immediately invalidated (401 -> /login)
    await adminPage.goto(`${WEB_BASE}/admin/users`, { waitUntil: 'domcontentloaded' })
    const viewerRow = adminPage.locator('tr', { hasText: VIEWER_EMAIL })
    await viewerRow.getByRole('button', { name: 'Disable' }).click()
    await adminPage.getByRole('button', { name: 'Confirm' }).click()
    await adminPage.waitForSelector('text=and revoked all active sessions.')

    // Viewer hits protected route -> receives 401 and redirects cleanly to /login
    await viewerPage.goto(`${WEB_BASE}/pipelines`, { waitUntil: 'domcontentloaded' })
    await viewerPage.waitForURL(/\/login/)
    await viewerCtx.close()

    // 9. Operator logs in again, then Admin resets Operator password -> Operator session immediately killed!
    const opCtx2 = await browser.newContext()
    const opPage2 = await opCtx2.newPage()
    attachErrorCollectors(opPage2, collectorState)
    await opPage2.goto(`${WEB_BASE}/login`, { waitUntil: 'domcontentloaded' })
    await opPage2.fill('#login-email', OP_EMAIL)
    await opPage2.fill('#login-password', OP_NEW_PASS)
    await opPage2.getByRole('button', { name: 'Sign In' }).click()
    await opPage2.waitForURL(`${WEB_BASE}/`)

    const opRow = adminPage.locator('tr', { hasText: OP_EMAIL })
    await opRow.getByRole('button', { name: 'Reset PW' }).click()
    await adminPage.fill('#rp-new-pw', OP_RESET_PASS)
    await adminPage.getByRole('button', { name: 'Confirm Password Reset' }).click()
    await adminPage.waitForSelector('text=Reset password and revoked prior sessions')

    assert.equal((await authedPageApi(opPage2, '/api/v1/auth/me', 'GET')).status, 401)
    collectorState.allowAuthConsole = false
    await opCtx2.close()

    // 10. Admin inspects Security Audit UI & filters events -> real events shown, zero secret leakage
    await adminPage.getByRole('link', { name: 'Security Audit' }).click()
    await adminPage.waitForURL(`${WEB_BASE}/admin/audit`)
    await adminPage.waitForSelector('h1:has-text("Security Audit Trail")')
    await adminPage.waitForSelector('tbody td:has-text("auth.login.success")')
    await adminPage.waitForSelector('tbody td:has-text("user.disabled")')
    await adminPage.selectOption('select[aria-label="Filter by outcome"]', 'denied')
    await adminPage.waitForSelector('tbody td:has-text("authz.denied")')

    const auditBody = await adminPage.textContent('body')
    for (const secret of [ADMIN_PASS, OP_TEMP_PASS, OP_NEW_PASS, OP_RESET_PASS, VIEWER_PASS, PG_PASS]) {
      assert.ok(!auditBody.includes(secret), 'Audit UI must never leak passwords or secrets')
    }

    // 11. Admin logs out -> protected page redirects cleanly back to /login
    await adminPage.getByRole('button', { name: 'Sign out' }).click()
    await adminPage.waitForURL(/\/login/)
    await adminPage.goto(`${WEB_BASE}/admin/users`, { waitUntil: 'domcontentloaded' })
    await adminPage.waitForURL(/\/login/)
    await adminCtx.close()
  } finally {
    await browser.close()
  }

  assert.equal(
    collectorState.consoleErrors.length,
    0,
    `Unexpected console errors: ${collectorState.consoleErrors.join('; ')}`,
  )
  assert.equal(
    collectorState.pageErrors.length,
    0,
    `Unexpected uncaught page errors: ${collectorState.pageErrors.join('; ')}`,
  )
  assert.equal(
    collectorState.serverErrors.length,
    0,
    `Unexpected 5xx HTTP responses: ${collectorState.serverErrors.join('; ')}`,
  )
  console.log('Task 13 Playwright E2E verified cleanly across all auth, RBAC, session & audit flows!')
}

run().catch((err) => {
  console.error(err)
  process.exit(1)
})
