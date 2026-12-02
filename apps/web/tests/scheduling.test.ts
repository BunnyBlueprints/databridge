import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { getScheduledJobStatusDisplay } from '../src/components/pipelines/runHelpers.ts'
import { listGlobalRuns } from '../src/services/monitoringService.ts'
import { RunApiClientError } from '../src/services/runService.ts'
import {
  createPipelineSchedule,
  deletePipelineSchedule,
  disablePipelineSchedule,
  enablePipelineSchedule,
  getPipelineSchedule,
  getSchedulerStatus,
  listPipelineScheduleHistory,
  listSchedulerJobs,
  listSchedules,
  previewSchedule,
  updatePipelineSchedule,
} from '../src/services/scheduleService.ts'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webSrcDir = path.resolve(__dirname, '..', 'src')

const PIPE_ID = '44444444-4444-8444-8444-444444444444'
const SCHED_ID = '66666666-6666-8666-8666-666666666666'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

test('scheduleService integrates all 11 Task 11 endpoints and query filters cleanly', async () => {
  const calls: Array<{ url: string; method: string; body?: string }> = []

  const fetcher: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = init?.method ?? 'GET'
    const body = typeof init?.body === 'string' ? init.body : undefined
    calls.push({ url, method, body })

    if (url.endsWith('/api/v1/schedules/preview')) {
      return jsonResponse({
        valid: true,
        scheduleType: 'cron',
        timezone: 'UTC',
        summary: "Cron '*/15 * * * *' (UTC)",
        occurrences: [],
      })
    }
    if (url.startsWith('/api/v1/schedules?')) {
      return jsonResponse({ items: [], total: 0, limit: 25, offset: 0 })
    }
    if (url.endsWith('/api/v1/scheduler/status')) {
      return jsonResponse({
        schedulerEnabled: true,
        workerRunning: true,
        databaseHealthy: true,
        pollIntervalSeconds: 5,
        enabledScheduleCount: 2,
        pendingJobCount: 0,
        claimedJobCount: 0,
        activeScheduledExecutionCount: 0,
        missedOccurrenceCount: 0,
        skippedOccurrenceCount: 0,
        maxConcurrentExecutions: 4,
      })
    }
    if (url.startsWith('/api/v1/scheduler/jobs?')) {
      return jsonResponse({ items: [], total: 0, limit: 15, offset: 5 })
    }
    if (url.startsWith(`/api/v1/pipelines/${PIPE_ID}/schedule/history`)) {
      return jsonResponse({ items: [], total: 0, limit: 10, offset: 0 })
    }
    if (
      url.endsWith(`/api/v1/pipelines/${PIPE_ID}/schedule/enable`) ||
      url.endsWith(`/api/v1/pipelines/${PIPE_ID}/schedule/disable`)
    ) {
      return jsonResponse({ id: SCHED_ID, pipelineId: PIPE_ID, scheduleVersion: 2 })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/schedule`) && method === 'DELETE') {
      return jsonResponse({ deleted: true, pipelineId: PIPE_ID, scheduleId: SCHED_ID })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/schedule`)) {
      return jsonResponse({ id: SCHED_ID, pipelineId: PIPE_ID, scheduleVersion: 1 })
    }
    if (url.startsWith('/api/v1/runs?')) {
      return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 })
    }
    return jsonResponse({ message: 'not found' }, 404)
  }

  await previewSchedule(
    {
      scheduleType: 'cron',
      cronExpression: '*/15 * * * *',
      timezone: 'UTC',
      count: 5,
    },
    { fetcher },
  )
  await createPipelineSchedule(
    PIPE_ID,
    {
      scheduleType: 'interval',
      intervalValue: 5,
      intervalUnit: 'minutes',
      timezone: 'UTC',
      isEnabled: true,
      misfirePolicy: 'skip_missed',
    },
    { fetcher },
  )
  await getPipelineSchedule(PIPE_ID, { fetcher })
  await updatePipelineSchedule(
    PIPE_ID,
    {
      scheduleType: 'cron',
      cronExpression: '*/10 * * * *',
      timezone: 'UTC',
      isEnabled: true,
      misfirePolicy: 'run_once_if_missed',
      expectedVersion: 1,
    },
    { fetcher },
  )
  await enablePipelineSchedule(PIPE_ID, 2, { fetcher })
  await disablePipelineSchedule(PIPE_ID, 3, { fetcher })
  await listPipelineScheduleHistory(
    PIPE_ID,
    { jobStatus: 'skipped', limit: 10, offset: 0 },
    { fetcher },
  )
  await listSchedules(
    { isEnabled: true, scheduleType: 'cron', pipelineId: PIPE_ID, q: 'orders', limit: 25, offset: 0 },
    { fetcher },
  )
  const health = await getSchedulerStatus({ fetcher })
  assert.equal(health.databaseHealthy, true)
  await listSchedulerJobs(
    { pipelineId: PIPE_ID, scheduleId: SCHED_ID, jobStatus: 'dispatched', limit: 15, offset: 5 },
    { fetcher },
  )
  await deletePipelineSchedule(PIPE_ID, { fetcher })
  await listGlobalRuns({ triggerType: 'scheduled' }, { fetcher })

  assert.equal(calls.length, 12)
  assert.equal(calls[3].method, 'PUT')
  assert.equal(calls[10].method, 'DELETE')
  assert.match(calls[7].url, /isEnabled=true/)
  assert.match(calls[7].url, /scheduleType=cron/)
  assert.match(calls[7].url, /q=orders/)
  assert.match(calls[9].url, /jobStatus=dispatched/)
  assert.match(calls[11].url, /triggerType=scheduled/)
})

test('scheduleService sanitizes HTML/secret errors, forwards 409 conflicts, and respects AbortSignal', async () => {
  const htmlErrFetcher: typeof fetch = async () =>
    new Response('<html>502 Bad Gateway password=TopSecretValue</html>', { status: 502 })

  await assert.rejects(
    () => getSchedulerStatus({ fetcher: htmlErrFetcher }),
    (err: unknown) => {
      assert.ok(err instanceof RunApiClientError)
      assert.doesNotMatch(err.message, /<html>|TopSecretValue/i)
      return true
    },
  )

  const conflictFetcher: typeof fetch = async () =>
    jsonResponse(
      {
        errorCode: 'SCHEDULE_VERSION_CONFLICT',
        message: 'Schedule version changed postgresql://u:pw@db:5432/app',
      },
      409,
    )

  await assert.rejects(
    () => disablePipelineSchedule(PIPE_ID, 1, { fetcher: conflictFetcher }),
    (err: unknown) => {
      assert.ok(err instanceof RunApiClientError)
      assert.equal(err.status, 409)
      assert.equal(err.errorCode, 'SCHEDULE_VERSION_CONFLICT')
      assert.doesNotMatch(err.message, /pw@db/i)
      return true
    },
  )

  const controller = new AbortController()
  controller.abort()
  await assert.rejects(
    () => listSchedules({}, { signal: controller.signal }),
    (err: unknown) => {
      assert.ok(err instanceof RunApiClientError)
      assert.equal(err.errorCode, 'ABORTED')
      return true
    },
  )
})

test('scheduled job status display helper covers all durable states honestly', () => {
  assert.deepEqual(getScheduledJobStatusDisplay('dispatched'), { label: 'Dispatched', tone: 'emerald' })
  assert.deepEqual(getScheduledJobStatusDisplay('claimed'), { label: 'Claimed', tone: 'sky' })
  assert.deepEqual(getScheduledJobStatusDisplay('pending'), { label: 'Pending', tone: 'slate' })
  assert.deepEqual(getScheduledJobStatusDisplay('skipped'), { label: 'Skipped', tone: 'amber' })
  assert.deepEqual(getScheduledJobStatusDisplay('cancelled'), { label: 'Cancelled', tone: 'zinc' })
  assert.deepEqual(getScheduledJobStatusDisplay('failed'), { label: 'Dispatch Failed', tone: 'rose' })
})

test('Task 11 frontend modules contain zero browser storage, eval, mocks, or client cron parsing', () => {
  const files = [
    path.join(webSrcDir, 'types', 'schedule.ts'),
    path.join(webSrcDir, 'services', 'scheduleService.ts'),
    path.join(webSrcDir, 'components', 'scheduling', 'ScheduleConfigForm.tsx'),
    path.join(webSrcDir, 'components', 'pipelines', 'PipelineSchedulePanel.tsx'),
    path.join(webSrcDir, 'pages', 'SchedulesPage.tsx'),
    path.join(webSrcDir, 'pages', 'RunMonitoringPage.tsx'),
  ]

  for (const filePath of files) {
    const src = fs.readFileSync(filePath, 'utf8')
    assert.doesNotMatch(src, /localStorage|sessionStorage|eval\(|new Function|croniter|cron-parser/i, filePath)
    assert.doesNotMatch(src, /mock[A-Za-z]*Fallback|fallbackMock/i, filePath)
  }

  // Verify visibility-aware, non-overlapping, stale-guarded polling across monitoring/schedule views
  for (const relPath of [
    ['pages', 'SchedulesPage.tsx'],
    ['pages', 'RunMonitoringPage.tsx'],
    ['pages', 'PipelineRunDetailView.tsx'],
    ['components', 'pipelines', 'PipelineRunHistoryPanel.tsx'],
  ]) {
    const viewSrc = fs.readFileSync(path.join(webSrcDir, ...relPath), 'utf8')
    assert.match(viewSrc, /visibilitychange/, relPath.join('/'))
    assert.match(viewSrc, /document\.hidden/, relPath.join('/'))
    assert.match(viewSrc, /inFlightRef/, relPath.join('/'))
    assert.match(viewSrc, /requestSeqRef/, relPath.join('/'))
  }

  // Verify Global Run Monitoring polls even when no active runs exist to detect new scheduled runs
  const monSrc = fs.readFileSync(path.join(webSrcDir, 'pages', 'RunMonitoringPage.tsx'), 'utf8')
  assert.match(monSrc, /BACKGROUND_MONITOR_POLL_MS\s*=\s*4_000/)

  // Verify skipped job badge differs completely from failed run/dispatch badge
  const skipped = getScheduledJobStatusDisplay('skipped')
  const failedJob = getScheduledJobStatusDisplay('failed')
  assert.notEqual(skipped.label, failedJob.label)
  assert.notEqual(skipped.tone, failedJob.tone)
})
