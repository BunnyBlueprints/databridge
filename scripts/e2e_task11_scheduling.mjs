import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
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

const PHASE = process.env.E2E_PHASE || 'part1'
const STATE_FILE = process.env.E2E_STATE_FILE || '/tmp/e2e11_state.json'
const API_BASE = process.env.E2E_API_BASE
const WEB_BASE = process.env.E2E_WEB_BASE
const PG_HOST = process.env.E2E_PG_HOST || '127.0.0.1'
const PG_PORT = Number(process.env.E2E_PG_PORT || '55437')
const PG_DB = process.env.E2E_PG_DB || 'databridge'
const PG_USER = process.env.E2E_PG_USER || 'databridge'
const PG_PASS = process.env.E2E_PG_PASS || 'test_db_pw'
const SRC_SCHEMA = process.env.E2E_SRC_SCHEMA
const DST_SCHEMA = process.env.E2E_DST_SCHEMA
const DB_URL = process.env.E2E_DB_URL
const PSQL_BIN = process.env.E2E_PSQL_BIN || '/opt/homebrew/opt/postgresql@16/bin/psql'

function psqlExec(sqlText) {
  return execFileSync(PSQL_BIN, [DB_URL, '-At', '-c', sqlText], { encoding: 'utf8' }).trim()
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

async function waitForCondition(fn, timeoutMs = 15000, stepMs = 300) {
  const deadline = Date.now() + timeoutMs
  let lastErr = null
  while (Date.now() < deadline) {
    try {
      const val = await fn()
      if (val) return val
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, stepMs))
  }
  if (lastErr) throw lastErr
  throw new Error(`Timed out after ${timeoutMs}ms waiting for E2E condition.`)
}

async function runPart1() {
  const consoleErrors = []
  const pageErrors = []
  const serverErrors = []
  const unexpected404s = []
  let scheduleCreated = false

  // Seed PostgreSQL connections, discover schemas, create mapping & ready incremental pipeline
  const srcConn = (
    await apiJson('/api/v1/connections', 'POST', {
      name: 'E2E T11 PG Src',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
  ).data
  const dstConn = (
    await apiJson('/api/v1/connections', 'POST', {
      name: 'E2E T11 PG Dst',
      connectorType: 'PostgreSQL',
      config: { host: PG_HOST, port: PG_PORT, database: PG_DB },
      credentials: { username: PG_USER, password: PG_PASS },
    })
  ).data
  assert.ok(srcConn.id && dstConn.id)

  assert.equal(
    (
      await apiJson(`/api/v1/connections/${srcConn.id}/discover`, 'POST', {
        options: { includeSchemas: [SRC_SCHEMA] },
      })
    ).status,
    200,
  )
  assert.equal(
    (
      await apiJson(`/api/v1/connections/${dstConn.id}/discover`, 'POST', {
        options: { includeSchemas: [DST_SCHEMA] },
      })
    ).status,
    200,
  )

  const mapRes = await apiJson('/api/v1/mappings', 'POST', {
    name: 'E2E T11 Orders Map',
    sourceConnectionId: srcConn.id,
    sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
    destinationConnectionId: dstConn.id,
    destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
    rules: [
      { mappingType: 'direct', sourceFieldPath: 'id', destinationFieldPath: 'id', ordinalPosition: 1 },
      { mappingType: 'direct', sourceFieldPath: 'customer_email', destinationFieldPath: 'customer_email', ordinalPosition: 2 },
      { mappingType: 'direct', sourceFieldPath: 'total_cents', destinationFieldPath: 'total_cents', ordinalPosition: 3 },
    ],
  })
  assert.equal(mapRes.status, 201)
  const mapId = mapRes.data.id
  assert.equal((await apiJson(`/api/v1/mappings/${mapId}/validate`, 'POST')).status, 200)

  const pipeRes = await apiJson('/api/v1/pipelines', 'POST', {
    name: 'E2E T11 Auto Incremental Pipeline',
    sourceConnectionId: srcConn.id,
    sourceObjectKey: `${SRC_SCHEMA}.orders_src`,
    destinationConnectionId: dstConn.id,
    destinationObjectKey: `${DST_SCHEMA}.orders_dst`,
    mappingId: mapId,
    syncMode: 'incremental',
    syncConfig: {
      batchSize: 50,
      cursorFieldPath: 'id',
      cursorStrategy: 'monotonic_id',
    },
    writeStrategy: 'upsert',
    writeConfig: { conflictKeyFields: ['id'] },
  })
  assert.equal(pipeRes.status, 201)
  const pipeId = pipeRes.data.id
  const valRes = await apiJson(`/api/v1/pipelines/${pipeId}/validate`, 'POST')
  assert.equal(valRes.data.status, 'ready')

  const browser = await chromium.launch({ headless: true })
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } })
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
  page.on('pageerror', (err) => pageErrors.push(String(err)))
  page.on('response', (res) => {
    if (res.status() >= 500) serverErrors.push(`${res.status()} ${res.url()}`)
    if (res.status() === 404) {
      if (!scheduleCreated && res.url().endsWith(`/api/v1/pipelines/${pipeId}/schedule`)) {
        return
      }
      unexpected404s.push(res.url())
    }
  })

  try {
    // 1. Navigate to /pipelines and open the pipeline detail page
    await page.goto(`${WEB_BASE}/pipelines`, { waitUntil: 'networkidle' })
    await page.getByText('E2E T11 Auto Incremental Pipeline').click()
    await page.getByText('Pipeline Schedule').waitFor({ state: 'visible' })
    await page.getByText('Manual Only').waitFor({ state: 'visible' })

    // 2. Configure an interval schedule + Preview next 5 occurrences via backend API in UI
    await page.getByRole('button', { name: /Configure Schedule/i }).click()
    await page.locator('#schedule-interval-value').fill('1')
    await page.locator('#schedule-misfire-policy').selectOption('run_once_if_missed')
    await page.getByRole('button', { name: /Preview Next 5 Executions/i }).click()
    await page.getByTestId('schedule-preview-list').waitFor({ state: 'visible' })
    const occCount = await page.getByTestId('schedule-preview-list').locator('li').count()
    assert.equal(occCount, 5)

    // Save schedule
    await page.getByRole('button', { name: /Create Schedule/i }).click()
    await page.getByTestId('pipeline-schedule-description').waitFor({ state: 'visible' })
    scheduleCreated = true

    // 3. Make schedule immediately due in PG so real background scheduler dispatches Run #1 automatically
    psqlExec(
      `UPDATE pipeline_schedules SET next_run_at = NOW() - INTERVAL '1 second' WHERE pipeline_id = '${pipeId}';`,
    )
    const run1 = await waitForCondition(async () => {
      const r = await apiJson(`/api/v1/runs?pipelineId=${pipeId}&triggerType=scheduled`)
      const first = r.data?.items?.[0]
      return first && first.status === 'completed' ? first : null
    }, 15000)
    assert.equal(run1.triggerType, 'scheduled')
    assert.equal(Number(psqlExec(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst;`)), 2)

    // Reload pipeline detail & verify Schedule History + Scheduled badge in Run History
    await page.reload({ waitUntil: 'networkidle' })
    await page.getByRole('button', { name: /Schedule History/i }).click()
    await page.getByText('Dispatched').first().waitFor({ state: 'visible' })
    await page.getByText('Scheduled').first().waitFor({ state: 'visible' })

    // Open Run #1 Detail & inspect Scheduled badge + SCHEDULE_TRIGGERED log entry
    await page.goto(`${WEB_BASE}/runs/${run1.id}`, { waitUntil: 'networkidle' })
    await page.getByText('Scheduled').first().waitFor({ state: 'visible' })
    await page.getByRole('tab', { name: /Logs/i }).click().catch(async () => {
      await page.getByRole('button', { name: /Logs/i }).click()
    })
    await page.getByText('SCHEDULE_TRIGGERED').waitFor({ state: 'visible' })

    // 4. Insert incremental row #3 -> trigger overlap protection first, then clean auto-tick #2!
    psqlExec(
      `INSERT INTO ${SRC_SCHEMA}.orders_src (id, customer_email, total_cents) VALUES (3, 'carol@example.com', 300);`,
    )
    const blockerRunId = crypto.randomUUID()
    psqlExec(`
      INSERT INTO sync_runs (
        id, pipeline_id, pipeline_version, mapping_id, mapping_version,
        trigger_type, sync_mode, write_strategy,
        source_connection_id, source_object_key,
        destination_connection_id, destination_object_key,
        execution_snapshot, status, execution_metadata
      )
      SELECT
        '${blockerRunId}'::uuid, id, pipeline_version, mapping_id, 1,
        'manual', 'incremental', 'upsert',
        source_connection_id, source_object_key,
        destination_connection_id, destination_object_key,
        '{"sourceConnectorType":"PostgreSQL","destinationConnectorType":"PostgreSQL"}'::jsonb,
        'running', '{}'::jsonb
      FROM pipelines WHERE id = '${pipeId}';
      UPDATE pipeline_schedules SET next_run_at = NOW() - INTERVAL '1 second' WHERE pipeline_id = '${pipeId}';
    `)
    await waitForCondition(async () => {
      const h = await apiJson(`/api/v1/pipelines/${pipeId}/schedule/history?jobStatus=skipped`)
      return h.data?.total >= 1 ? h.data.items[0] : null
    }, 15000)

    // Clear blocker & trigger automated incremental tick #2
    psqlExec(`
      UPDATE sync_runs SET status = 'cancelled', finished_at = NOW(), updated_at = NOW() WHERE id = '${blockerRunId}';
      UPDATE pipeline_schedules SET next_run_at = NOW() - INTERVAL '1 second' WHERE pipeline_id = '${pipeId}';
    `)
    const run2 = await waitForCondition(async () => {
      const r = await apiJson(`/api/v1/runs?pipelineId=${pipeId}&triggerType=scheduled`)
      return r.data?.total >= 2 && r.data.items[0].status === 'completed' ? r.data.items[0] : null
    }, 15000)
    assert.ok(run2)
    assert.equal(Number(psqlExec(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst;`)), 3)

    // 5. Visit global /schedules page -> check Scheduler Healthy + disable/enable toggle
    await page.getByRole('link', { name: /Schedules/i }).click()
    await page.getByText('Scheduler Healthy').waitFor({ state: 'visible' })
    await page.getByTestId('scheduler-health-worker').waitFor({ state: 'visible' })
    await page.getByText('E2E T11 Auto Incremental Pipeline').first().waitFor({ state: 'visible' })

    const rowToggleBtn = page.getByRole('button', { name: /^Disable$/i }).first()
    await rowToggleBtn.click()
    await waitForCondition(async () => {
      const sc = await apiJson(`/api/v1/pipelines/${pipeId}/schedule`)
      return sc.data?.isEnabled === false ? sc.data : null
    }, 8000)

    await page.getByRole('button', { name: /^Enable$/i }).first().click()
    await waitForCondition(async () => {
      const sc = await apiJson(`/api/v1/pipelines/${pipeId}/schedule`)
      return sc.data?.isEnabled === true ? sc.data : null
    }, 8000)

    // 6. Visit global /runs page & apply Trigger: Scheduled filter
    await page.getByRole('link', { name: /Run Monitor/i }).click()
    await page.getByLabel('Filter by trigger type').selectOption('scheduled')
    await page
      .locator('table')
      .getByText('E2E T11 Auto Incremental Pipeline')
      .first()
      .waitFor({ state: 'visible' })
    await page.locator('table').getByText('Scheduled').first().waitFor({ state: 'visible' })

    // 7. Seed an expired interrupted claimed job from crashed server for part2 recovery test
    psqlExec(`
      INSERT INTO scheduled_execution_jobs (
        id, schedule_id, pipeline_id, schedule_version,
        scheduled_for, occurrence_key, job_status,
        claim_id, claim_expires_at, attempt_count, metadata
      )
      SELECT
        'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'::uuid, id, pipeline_id, schedule_version,
        NOW() + INTERVAL '5 minutes',
        id::text || ':restart-test',
        'claimed',
        '11111111-2222-4333-8444-555555555555'::uuid,
        NOW() - INTERVAL '10 seconds',
        1,
        '{}'::jsonb
      FROM pipeline_schedules WHERE pipeline_id = '${pipeId}';
    `)

    writeFileSync(STATE_FILE, JSON.stringify({ pipeId, run1Id: run1.id, run2Id: run2.id }))
  } finally {
    await browser.close()
  }

  assert.deepEqual(consoleErrors, [], `Console errors: ${consoleErrors.join('; ')}`)
  assert.deepEqual(pageErrors, [], `Page errors: ${pageErrors.join('; ')}`)
  assert.deepEqual(serverErrors, [], `5xx errors: ${serverErrors.join('; ')}`)
  assert.deepEqual(unexpected404s, [], `Unexpected 404 errors: ${unexpected404s.join('; ')}`)
}

async function runPart2() {
  const { pipeId } = JSON.parse(readFileSync(STATE_FILE, 'utf8'))
  const consoleErrors = []
  const pageErrors = []
  const serverErrors = []

  // Verify startup reconciliation reset the interrupted claimed job back to pending (never stuck 'claimed')
  const jobStatus = psqlExec(
    `SELECT job_status FROM scheduled_execution_jobs WHERE id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';`,
  )
  assert.equal(jobStatus, 'pending')

  // Verify destination rows remained exact (3) with zero duplication after restart
  assert.equal(Number(psqlExec(`SELECT COUNT(*) FROM ${DST_SCHEMA}.orders_dst;`)), 3)

  const unexpected404s = []
  const browser = await chromium.launch({ headless: true })
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } })
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text())
  })
  page.on('pageerror', (err) => pageErrors.push(String(err)))
  page.on('response', (res) => {
    if (res.status() >= 500) serverErrors.push(`${res.status()} ${res.url()}`)
    if (res.status() === 404) unexpected404s.push(res.url())
  })

  try {
    await page.goto(`${WEB_BASE}/schedules`, { waitUntil: 'networkidle' })
    await page.getByText('Scheduler Healthy').waitFor({ state: 'visible' })
    await page.getByText('E2E T11 Auto Incremental Pipeline').first().waitFor({ state: 'visible' })

    const pipeHist = await apiJson(`/api/v1/pipelines/${pipeId}/schedule/history`)
    assert.ok(pipeHist.data.total >= 3)
  } finally {
    await browser.close()
  }

  assert.deepEqual(consoleErrors, [], `Console errors: ${consoleErrors.join('; ')}`)
  assert.deepEqual(pageErrors, [], `Page errors: ${pageErrors.join('; ')}`)
  assert.deepEqual(serverErrors, [], `5xx errors: ${serverErrors.join('; ')}`)
  assert.deepEqual(unexpected404s, [], `Unexpected 404 errors: ${unexpected404s.join('; ')}`)
}

if (PHASE === 'part1') {
  await runPart1()
} else {
  await runPart2()
}
