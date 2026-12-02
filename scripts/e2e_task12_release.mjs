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
const PG_PORT = Number(process.env.E2E_PG_PORT || '55446')
const PG_DB = process.env.E2E_PG_DB || 'databridge'
const PG_USER = process.env.E2E_PG_USER || 'databridge'
const PG_PASS = process.env.E2E_PG_PASS || 'test_db_pw'
const SRC_SCHEMA = process.env.E2E_SRC_SCHEMA
const DST_SCHEMA = process.env.E2E_DST_SCHEMA
const PSQL_BIN = process.env.E2E_PSQL_BIN || 'psql'

function psqlScalar(sqlText) {
  return execFileSync(PSQL_BIN, [DB_URL, '-At', '-c', sqlText], {
    encoding: 'utf8',
  }).trim()
}

async function apiJson(path, method = 'GET', body = undefined) {
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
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

async function run() {
  assert(API_BASE && WEB_BASE && DB_URL && SRC_SCHEMA && DST_SCHEMA, 'Missing E2E env vars')

  const browser = await chromium.launch({ headless: true })
  const context = await browser.newContext()
  const page = await context.newPage()

  const consoleErrors = []
  const pageErrors = []
  const unexpectedResponses = []
  let scheduleCreated = false
  let createdPipelineId = null

  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      const text = msg.text()
      if (
        !scheduleCreated &&
        text === 'Failed to load resource: the server responded with a status of 404 (Not Found)'
      ) {
        return
      }
      consoleErrors.push(text)
    }
  })
  page.on('pageerror', (err) => {
    pageErrors.push(String(err))
  })
  page.on('response', (res) => {
    const status = res.status()
    if (status >= 500) {
      unexpectedResponses.push(`${status} ${res.url()}`)
    } else if (status === 404) {
      if (
        !scheduleCreated &&
        createdPipelineId &&
        res.url().endsWith(`/api/v1/pipelines/${createdPipelineId}/schedule`)
      ) {
        return
      }
      unexpectedResponses.push(`${status} ${res.url()}`)
    }
  })

  try {
    // 1. Dashboard loads real live state with zero mock placeholders
    await page.goto(`${WEB_BASE}/`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Overview")')
    await page.waitForSelector('text=Scheduler Online')
    const dashBody = await page.textContent('body')
    assert(!dashBody.includes('Mock Data'), 'Dashboard must not contain Mock Data')
    assert(!dashBody.includes('Alex Rivera'), 'Dashboard must not contain mock profile')
    assert(!dashBody.includes('Acme Corp'), 'Dashboard must not contain mock workspace')

    // 2. Settings diagnostics, connector matrix, retention dry-run & dark/light toggle
    await page.goto(`${WEB_BASE}/settings`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Settings & Runtime Diagnostics")')
    await page.waitForSelector('text=PostgreSQL')
    await page.waitForSelector('text=MongoDB')
    const dryRunBtn = page.locator('button:has-text("Preview Eligible Rows")')
    await dryRunBtn.click()
    await page.waitForSelector('text=Dry-run preview')

    // Theme toggle switches html.dark cleanly and restores light mode
    const darkToggle = page.getByRole('button', { name: 'Dark', exact: true })
    await darkToggle.click()
    const hasDark = await page.evaluate(() =>
      document.documentElement.classList.contains('dark'),
    )
    assert(hasDark, 'Expected html.dark after toggling Dark theme')
    await page.getByRole('button', { name: 'Light', exact: true }).click()
    const stillDark = await page.evaluate(() =>
      document.documentElement.classList.contains('dark'),
    )
    assert(!stillDark, 'Expected light mode restored')

    // 3. Provision Connections -> Discover -> Mapping -> Validate -> Pipeline -> Validate
    const srcConn = await apiJson('/api/v1/connections', 'POST', {
      name: 'Release E2E Source PG',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
    assert.equal(srcConn.status, 201)
    const dstConn = await apiJson('/api/v1/connections', 'POST', {
      name: 'Release E2E Dest PG',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
    assert.equal(dstConn.status, 201)

    // Verify Connections page renders real created connections cleanly
    await page.goto(`${WEB_BASE}/connections`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('text=Release E2E Source PG')
    await page.waitForSelector('text=Release E2E Dest PG')

    assert.equal(
      (
        await apiJson(`/api/v1/connections/${srcConn.data.id}/discover`, 'POST', {
          options: { includeSchemas: [SRC_SCHEMA] },
        })
      ).status,
      200,
    )
    assert.equal(
      (
        await apiJson(`/api/v1/connections/${dstConn.data.id}/discover`, 'POST', {
          options: { includeSchemas: [DST_SCHEMA] },
        })
      ).status,
      200,
    )

    // Verify Data Explorer route lazy chunk loads cleanly
    await page.goto(`${WEB_BASE}/data-explorer`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Data Explorer")')
    await page
      .locator('option:has-text("Release E2E Source PG")')
      .first()
      .waitFor({ state: 'attached' })

    const mapping = await apiJson('/api/v1/mappings', 'POST', {
      name: 'Release E2E Orders Mapping',
      sourceConnectionId: srcConn.data.id,
      sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
      destinationConnectionId: dstConn.data.id,
      destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
      rules: [
        {
          mappingType: 'direct',
          sourceFieldPath: 'id',
          destinationFieldPath: 'id',
          ordinalPosition: 1,
        },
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
    assert.equal(mapping.status, 201)
    assert.equal(
      (await apiJson(`/api/v1/mappings/${mapping.data.id}/validate`, 'POST')).status,
      200,
    )

    // Verify Mapping Studio route lazy chunk loads cleanly
    await page.goto(`${WEB_BASE}/mapping-studio`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('text=Release E2E Orders Mapping')

    const pipeline = await apiJson('/api/v1/pipelines', 'POST', {
      name: 'Release E2E Orders Pipeline',
      sourceConnectionId: srcConn.data.id,
      sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
      destinationConnectionId: dstConn.data.id,
      destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
      mappingId: mapping.data.id,
      syncMode: 'incremental',
      syncConfig: {
        batchSize: 50,
        cursorStrategy: 'monotonic_id',
        cursorFieldPath: 'id',
      },
      writeStrategy: 'upsert',
      writeConfig: { conflictKeyFields: ['id'], commitPerBatch: true },
    })
    assert.equal(pipeline.status, 201)
    createdPipelineId = pipeline.data.id
    assert.equal(
      (await apiJson(`/api/v1/pipelines/${pipeline.data.id}/validate`, 'POST')).status,
      200,
    )

    // 4. Open Pipelines page, trigger manual run via API/UI, check destination DB & Run Monitor
    await page.goto(`${WEB_BASE}/pipelines/${pipeline.data.id}`, {
      waitUntil: 'domcontentloaded',
    })
    await page.waitForSelector('text=Release E2E Orders Pipeline')

    const manualRun = await apiJson(
      `/api/v1/pipelines/${pipeline.data.id}/runs`,
      'POST',
      { waitForCompletion: true },
    )
    assert.equal(manualRun.status, 202)
    assert.equal(manualRun.data.status, 'completed')
    assert.equal(manualRun.data.cursorAfter, '2')

    const dstCount1 = psqlScalar(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst`)
    assert.equal(dstCount1, '2')

    // Check Run Detail view shows logs and checkpoints cleanly
    await page.goto(`${WEB_BASE}/runs/${manualRun.data.id}`, {
      waitUntil: 'domcontentloaded',
    })
    await page.waitForSelector('text=completed')

    // 5. Configure schedule & test 2-step Confirm Remove guard in Pipelines schedule tab
    const schedRes = await apiJson(
      `/api/v1/pipelines/${pipeline.data.id}/schedule`,
      'POST',
      {
        isEnabled: true,
        scheduleType: 'interval',
        intervalValue: 1,
        intervalUnit: 'minutes',
        timezone: 'UTC',
        overlapPolicy: 'skip_if_running',
        misfirePolicy: 'run_once_if_missed',
      },
    )
    assert(
      schedRes.status === 200 || schedRes.status === 201,
      `Expected 200/201 creating schedule, got ${schedRes.status}`,
    )
    scheduleCreated = true

    // Append row 3 in source and advance schedule due timestamp so real background scheduler dispatches
    psqlScalar(
      `INSERT INTO ${SRC_SCHEMA}.orders_src (id, customer_email, total_cents) VALUES (3, 'carol@example.com', 300)`,
    )
    psqlScalar(
      `UPDATE pipeline_schedules SET next_run_at = NOW() - INTERVAL '1 second' WHERE pipeline_id = '${pipeline.data.id}'`,
    )
    await waitFor(
      () => psqlScalar(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst`) === '3',
      'scheduled incremental sync to replicate row 3',
      25000,
      500,
    )

    // Visit /schedules, /runs, and / Dashboard to confirm live data renders cleanly
    await page.goto(`${WEB_BASE}/schedules`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Schedules")')
    await page
      .locator('a:has-text("Release E2E Orders Pipeline"), td:has-text("Release E2E Orders Pipeline"), span:has-text("Release E2E Orders Pipeline")')
      .first()
      .waitFor({ state: 'visible' })

    await page.goto(`${WEB_BASE}/runs`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Run Monitor")')
    await page
      .locator('td:has-text("Release E2E Orders Pipeline")')
      .first()
      .waitFor({ state: 'visible' })

    // Test Confirm Remove guard inside Pipeline detail panel
    await page.goto(`${WEB_BASE}/pipelines/${pipeline.data.id}`, {
      waitUntil: 'domcontentloaded',
    })
    await page.waitForSelector('[data-testid="pipeline-schedule-description"]')
    await page.getByRole('button', { name: 'Remove', exact: true }).click()
    await page.waitForSelector('button:has-text("Confirm Remove")')
    await page.getByRole('button', { name: 'Cancel', exact: true }).click()

    await page.goto(`${WEB_BASE}/`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('h1:has-text("Overview")')
    await page
      .locator('text=Release E2E Orders Pipeline')
      .first()
      .waitFor({ state: 'visible' })

    // 6. Verify no credentials or secrets ever stored in browser Web Storage
    const storageKeys = await page.evaluate(() => ({
      local: Object.keys(window.localStorage),
      session: Object.keys(window.sessionStorage),
      localValues: Object.entries(window.localStorage),
    }))
    for (const [k, v] of storageKeys.localValues) {
      assert.equal(k, 'databridge.theme', `Unexpected localStorage key: ${k}`)
      assert(!String(v).includes(PG_PASS), 'Secret leaked into localStorage')
    }
    assert.equal(
      storageKeys.session.length,
      0,
      `Unexpected sessionStorage keys: ${storageKeys.session.join(',')}`,
    )

    assert.equal(
      consoleErrors.length,
      0,
      `Console errors detected: ${consoleErrors.join(' | ')}`,
    )
    assert.equal(
      pageErrors.length,
      0,
      `Uncaught page errors detected: ${pageErrors.join(' | ')}`,
    )
    assert.equal(
      unexpectedResponses.length,
      0,
      `Unexpected HTTP 404/5xx responses: ${unexpectedResponses.join(' | ')}`,
    )

    console.log('TASK12_RELEASE_E2E_PASSED')
  } finally {
    await browser.close()
  }
}

run().catch((err) => {
  console.error(err)
  process.exit(1)
})
