import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  formatRatePercent,
  formatThroughput,
  getLogSeverityDisplay,
} from '../src/components/pipelines/runHelpers.ts'
import {
  cleanupExecutionLogs,
  getGlobalMonitoringMetrics,
  getPipelineMetrics,
  getRunDetail,
  getRunMetrics,
  listGlobalRuns,
  listRunLogs,
} from '../src/services/monitoringService.ts'
import { RunApiClientError } from '../src/services/runService.ts'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webSrcDir = path.resolve(__dirname, '..', 'src')

const PIPE_ID = '44444444-4444-8444-8444-444444444444'
const RUN_ID = '55555555-5555-4555-8555-555555555555'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

test('monitoringService integrates global history, detail, logs, metrics, and retention endpoints', async () => {
  const calls: Array<{ url: string; method: string; body?: string }> = []

  const fetcher: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = init?.method ?? 'GET'
    const body = typeof init?.body === 'string' ? init.body : undefined
    calls.push({ url, method, body })

    if (url.startsWith('/api/v1/runs?')) {
      return jsonResponse({ items: [], total: 0, limit: 25, offset: 50 })
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}/detail`)) {
      return jsonResponse({
        run: { id: RUN_ID, pipelineId: PIPE_ID },
        metrics: { runId: RUN_ID, timing: {}, processing: {}, performance: {} },
        reliability: { runId: RUN_ID, canResume: false, canAbort: false },
        checkpointCounts: { total: 0 },
        timeline: [],
      })
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}/metrics`)) {
      return jsonResponse({ runId: RUN_ID, pipelineId: PIPE_ID })
    }
    if (url.includes(`/api/v1/runs/${RUN_ID}/logs`)) {
      return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 })
    }
    if (url.includes(`/api/v1/pipelines/${PIPE_ID}/metrics`)) {
      return jsonResponse({ pipelineId: PIPE_ID, windowHours: 24 })
    }
    if (url.includes('/api/v1/monitoring/metrics')) {
      return jsonResponse({ windowHours: 720, statusCounts: { total: 0 } })
    }
    if (url.endsWith('/api/v1/monitoring/logs/retention')) {
      return jsonResponse({
        retentionDays: 30,
        cutoffTimestamp: '2026-01-01T00:00:00Z',
        dryRun: true,
        eligibleCount: 12,
        deletedCount: 0,
        activeRunsProtected: 1,
        batchLimit: 5000,
      })
    }
    return jsonResponse({ message: 'unexpected route' }, 404)
  }

  const runs = await listGlobalRuns(
    {
      pipelineId: PIPE_ID,
      status: 'completed',
      connectorType: 'PostgreSQL',
      syncMode: 'incremental',
      q: 'orders',
      sortBy: 'duration_ms',
      sortOrder: 'asc',
      limit: 25,
      offset: 50,
    },
    { fetcher },
  )
  assert.equal(runs.limit, 25)
  assert.match(calls[0].url, /pipelineId=44444444/)
  assert.match(calls[0].url, /status=completed/)
  assert.match(calls[0].url, /connectorType=PostgreSQL/)
  assert.match(calls[0].url, /sortBy=duration_ms/)
  assert.match(calls[0].url, /sortOrder=asc/)

  await getRunDetail(RUN_ID, { fetcher })
  await getRunMetrics(RUN_ID, { fetcher })
  await listRunLogs(
    RUN_ID,
    { severity: 'ERROR', eventCode: 'RETRY_SCHEDULED', q: 'timeout', limit: 50, offset: 0 },
    { fetcher },
  )
  assert.match(calls[3].url, /severity=ERROR/)
  assert.match(calls[3].url, /eventCode=RETRY_SCHEDULED/)

  await getPipelineMetrics(PIPE_ID, 24, { fetcher })
  assert.match(calls[4].url, /windowHours=24/)

  await getGlobalMonitoringMetrics(
    { windowHours: 720, connectorType: 'MongoDB', syncMode: 'full' },
    { fetcher },
  )
  assert.match(calls[5].url, /windowHours=720/)
  assert.match(calls[5].url, /connectorType=MongoDB/)

  const cleanup = await cleanupExecutionLogs(
    { retentionDays: 30, dryRun: true, batchLimit: 5000 },
    { fetcher },
  )
  assert.equal(calls[6].method, 'POST')
  assert.equal(cleanup.eligibleCount, 12)
  assert.equal(cleanup.activeRunsProtected, 1)
})

test('monitoringService sanitizes HTML/secret API errors and respects AbortSignal', async () => {
  const htmlFetcher: typeof fetch = async () =>
    new Response(
      '<html><body>DB error postgresql://admin:SuperSecret99@10.0.0.1/prod</body></html>',
      { status: 500, headers: { 'Content-Type': 'text/html' } },
    )

  await assert.rejects(
    () => getGlobalMonitoringMetrics({}, { fetcher: htmlFetcher }),
    (err: unknown) => {
      assert.ok(err instanceof RunApiClientError)
      assert.equal(err.status, 500)
      assert.ok(!err.message.includes('<html>'))
      assert.ok(!err.message.includes('SuperSecret99'))
      return true
    },
  )

  const controller = new AbortController()
  controller.abort()
  await assert.rejects(
    () => listGlobalRuns({}, { signal: controller.signal, fetcher: htmlFetcher }),
    (err: unknown) => {
      assert.ok(err instanceof RunApiClientError)
      assert.equal(err.isAborted, true)
      return true
    },
  )
})

test('runHelpers observability formatting distinguishes null/unavailable vs real zero', () => {
  assert.equal(formatThroughput(null, 'rows/s'), '—')
  assert.equal(formatThroughput(undefined, 'rows/s'), '—')
  assert.equal(formatThroughput(0, 'rows/s'), '0 rows/s')
  assert.equal(formatThroughput(1234.5, 'rows/s'), '1,234.5 rows/s')

  assert.equal(formatRatePercent(null), '—')
  assert.equal(formatRatePercent(0), '0.0%')
  assert.equal(formatRatePercent(98.45), '98.5%')

  assert.equal(getLogSeverityDisplay('ERROR').tone, 'rose')
  assert.equal(getLogSeverityDisplay('WARNING').tone, 'amber')
  assert.equal(getLogSeverityDisplay('INFO').tone, 'emerald')
  assert.equal(getLogSeverityDisplay('DEBUG').tone, 'zinc')
})

test('monitoring UI modules contain zero browser storage, eval, or mock fallbacks', () => {
  const files = [
    path.join(webSrcDir, 'services', 'monitoringService.ts'),
    path.join(webSrcDir, 'pages', 'RunMonitoringPage.tsx'),
    path.join(webSrcDir, 'pages', 'PipelineRunDetailView.tsx'),
    path.join(webSrcDir, 'components', 'monitoring', 'MonitoringMetricsCharts.tsx'),
    path.join(webSrcDir, 'components', 'monitoring', 'PipelineMonitoringSummaryPanel.tsx'),
    path.join(webSrcDir, 'components', 'monitoring', 'RunExecutionTimeline.tsx'),
    path.join(webSrcDir, 'components', 'monitoring', 'RunLogsExplorer.tsx'),
  ]

  for (const filePath of files) {
    const content = fs.readFileSync(filePath, 'utf8')
    assert.ok(!content.includes('localStorage'), `Unexpected localStorage in ${filePath}`)
    assert.ok(!content.includes('sessionStorage'), `Unexpected sessionStorage in ${filePath}`)
    assert.ok(!content.includes('mockDashboardData'), `Unexpected mock import in ${filePath}`)
    assert.ok(!/\beval\s*\(/.test(content), `Unexpected eval() in ${filePath}`)
  }
})
