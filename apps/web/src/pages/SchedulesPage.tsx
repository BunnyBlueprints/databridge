import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Activity,
  AlertCircle,
  CalendarClock,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  ExternalLink,
  Loader2,
  Power,
  RefreshCw,
  Search,
  ServerCrash,
} from 'lucide-react'
import { formatPipelineTimestamp } from '../components/pipelines/pipelineHelpers.ts'
import {
  getRunStatusDisplay,
  getScheduledJobStatusDisplay,
} from '../components/pipelines/runHelpers.ts'
import { Badge } from '../components/ui/Badge.tsx'
import { Button } from '../components/ui/Button.tsx'
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from '../components/ui/Card.tsx'
import { RunApiClientError } from '../services/runService.ts'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { PERMISSIONS } from '../types/auth.ts'
import {
  disablePipelineSchedule,
  enablePipelineSchedule,
  getSchedulerStatus,
  listSchedulerJobs,
  listSchedules,
} from '../services/scheduleService.ts'
import type {
  PipelineScheduleRecord,
  ScheduledExecutionJobRecord,
  SchedulerHealthResponse,
  ScheduleType,
} from '../types/schedule.ts'

const PAGE_SIZE = 20
const SCHEDULER_REFRESH_MS = 10_000

export function SchedulesPage() {
  const { hasPermission } = useAuth()
  const canWriteSchedules = hasPermission(PERMISSIONS.SCHEDULES_WRITE)
  const [schedules, setSchedules] = useState<PipelineScheduleRecord[]>([])
  const [totalSchedules, setTotalSchedules] = useState<number>(0)
  const [jobs, setJobs] = useState<ScheduledExecutionJobRecord[]>([])
  const [health, setHealth] = useState<SchedulerHealthResponse | null>(null)

  const [enabledFilter, setEnabledFilter] = useState<'all' | 'true' | 'false'>(
    'all',
  )
  const [typeFilter, setTypeFilter] = useState<ScheduleType | ''>('')
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [offset, setOffset] = useState<number>(0)

  const [isLoading, setIsLoading] = useState<boolean>(true)
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false)
  const [togglingId, setTogglingId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const loadedOnceRef = useRef<boolean>(false)
  const inFlightRef = useRef<boolean>(false)
  const requestSeqRef = useRef<number>(0)

  const loadAll = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (opts?.silent && inFlightRef.current) return
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const seq = ++requestSeqRef.current
      inFlightRef.current = true

      if (!loadedOnceRef.current && !opts?.silent) {
        setIsLoading(true)
      } else {
        setIsRefreshing(true)
      }

      try {
        const [schedRes, healthRes, jobsRes] = await Promise.all([
          listSchedules(
            {
              isEnabled:
                enabledFilter === 'all' ? undefined : enabledFilter === 'true',
              scheduleType: typeFilter || undefined,
              q: searchQuery.trim() || undefined,
              limit: PAGE_SIZE,
              offset,
            },
            { signal: controller.signal },
          ),
          getSchedulerStatus({ signal: controller.signal }),
          listSchedulerJobs({ limit: 15, offset: 0 }, { signal: controller.signal }),
        ])
        if (seq !== requestSeqRef.current || controller.signal.aborted) return
        loadedOnceRef.current = true
        setSchedules(schedRes.items)
        setTotalSchedules(schedRes.total)
        setHealth(healthRes)
        setJobs(jobsRes.items)
        setError(null)
      } catch (err) {
        if (seq !== requestSeqRef.current) return
        if (err instanceof RunApiClientError && err.isAborted) return
        setError(
          err instanceof Error
            ? err.message
            : 'Unable to load pipeline schedules and scheduler diagnostics.',
        )
      } finally {
        if (seq === requestSeqRef.current) {
          inFlightRef.current = false
        }
        if (seq === requestSeqRef.current && !controller.signal.aborted) {
          setIsLoading(false)
          setIsRefreshing(false)
        }
      }
    },
    [enabledFilter, typeFilter, searchQuery, offset],
  )

  useEffect(() => {
    void loadAll()
    return () => abortRef.current?.abort()
  }, [loadAll])

  // Visibility-aware periodic refresh without overlapping polls
  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      void loadAll({ silent: true })
    }
    const timer = window.setInterval(tick, SCHEDULER_REFRESH_MS)
    const onVis = () => {
      if (!document.hidden) {
        void loadAll({ silent: true })
      }
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [loadAll])

  const handleToggle = async (item: PipelineScheduleRecord) => {
    setTogglingId(item.id)
    setError(null)
    try {
      if (item.isEnabled) {
        await disablePipelineSchedule(item.pipelineId, item.scheduleVersion)
      } else {
        await enablePipelineSchedule(item.pipelineId, item.scheduleVersion)
      }
      await loadAll({ silent: true })
    } catch (err) {
      setError(
        err instanceof Error ? err.message : 'Unable to update schedule state.',
      )
    } finally {
      setTogglingId(null)
    }
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">
              Pipeline Schedules &amp; Background Dispatcher
            </h1>
            {health && (
              <Badge
                tone={
                  health.workerRunning && health.databaseHealthy
                    ? 'emerald'
                    : 'rose'
                }
                dot
              >
                {health.workerRunning && health.databaseHealthy
                  ? 'Scheduler Healthy'
                  : !health.databaseHealthy
                    ? 'DB Unavailable'
                    : health.schedulerEnabled
                      ? 'Worker Stopped'
                      : 'Scheduler Disabled'}
              </Badge>
            )}
          </div>
          <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">
            Configure recurring interval or cron execution schedules, inspect atomic dispatch backlog, and monitor automated runs.
          </p>
        </div>

        <Button
          variant="secondary"
          size="sm"
          disabled={isLoading || isRefreshing}
          onClick={() => void loadAll()}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isLoading || isRefreshing ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          <span>Refresh</span>
        </Button>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {health && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">Worker &amp; DB</div>
              <div
                data-testid="scheduler-health-worker"
                className="mt-1 flex items-center gap-1.5 text-xs font-semibold text-zinc-900 dark:text-zinc-100"
              >
                {health.workerRunning && health.databaseHealthy ? (
                  <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                ) : (
                  <ServerCrash className="h-4 w-4 text-rose-600" />
                )}
                <span>
                  {health.workerRunning ? 'Running' : 'Stopped'} /{' '}
                  {health.databaseHealthy ? 'DB OK' : 'DB Down'}
                </span>
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Poll every {health.pollIntervalSeconds}s
              </div>
            </CardContent>
          </Card>

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">Enabled Schedules</div>
              <div
                data-testid="scheduler-enabled-count"
                className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100"
              >
                {health.enabledScheduleCount}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Total listed: {totalSchedules}
              </div>
            </CardContent>
          </Card>

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">
                Active Scheduled Runs
              </div>
              <div className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100">
                {health.activeScheduledExecutionCount} /{' '}
                {health.maxConcurrentExecutions}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Pending jobs: {health.pendingJobCount} • Claimed:{' '}
                {health.claimedJobCount}
              </div>
            </CardContent>
          </Card>

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">Skipped / Missed</div>
              <div className="mt-1 font-mono text-lg font-semibold text-amber-700 dark:text-amber-400">
                {health.skippedOccurrenceCount} / {health.missedOccurrenceCount}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Overlap &amp; misfire guard
              </div>
            </CardContent>
          </Card>

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">Next Execution</div>
              <div className="mt-1 text-xs font-medium text-zinc-900 dark:text-zinc-100">
                {health.nextScheduledExecutionAt
                  ? formatPipelineTimestamp(health.nextScheduledExecutionAt)
                  : 'None'}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Last poll:{' '}
                {health.lastSuccessfulPollAt
                  ? formatPipelineTimestamp(health.lastSuccessfulPollAt)
                  : '—'}
              </div>
            </CardContent>
          </Card>

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3.5">
              <div className="text-[11px] text-zinc-500">Last Error</div>
              <div className="mt-1 truncate font-mono text-xs text-zinc-800 dark:text-zinc-200">
                {health.lastErrorCode ?? 'None'}
              </div>
              <div className="mt-0.5 truncate text-[11px] text-zinc-500">
                {health.lastErrorMessage ?? 'Healthy heartbeat'}
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader className="flex flex-col gap-3 px-4 py-3 dark:border-zinc-800">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <CalendarClock
                className="h-4 w-4 text-emerald-600"
                aria-hidden="true"
              />
              <CardTitle className="dark:text-zinc-100">
                Configured Pipeline Schedules
              </CardTitle>
              <Badge tone="zinc">{totalSchedules}</Badge>
            </div>
            <Link
              to="/pipelines"
              className="text-xs font-medium text-emerald-700 hover:underline dark:text-emerald-400"
            >
              Configure on Pipeline Detail →
            </Link>
          </div>

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <div className="relative">
              <Search
                className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-zinc-400"
                aria-hidden="true"
              />
              <input
                type="search"
                aria-label="Search schedules by pipeline, cron, or timezone"
                placeholder="Search pipeline, cron, timezone…"
                value={searchQuery}
                onChange={(e) => {
                  setSearchQuery(e.target.value)
                  setOffset(0)
                }}
                className="h-8 w-full rounded-md border border-zinc-200 bg-white pr-3 pl-8 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <select
              aria-label="Filter by schedule enabled state"
              value={enabledFilter}
              onChange={(e) => {
                setEnabledFilter(e.target.value as 'all' | 'true' | 'false')
                setOffset(0)
              }}
              className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="all">All States</option>
              <option value="true">Enabled Only</option>
              <option value="false">Disabled Only</option>
            </select>

            <select
              aria-label="Filter by schedule type"
              value={typeFilter}
              onChange={(e) => {
                setTypeFilter(e.target.value as ScheduleType | '')
                setOffset(0)
              }}
              className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="">All Schedule Types</option>
              <option value="interval">Interval</option>
              <option value="cron">Cron</option>
            </select>
          </div>
        </CardHeader>

        <CardContent className="p-0">
          {isLoading && schedules.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-8 text-xs text-zinc-500">
              <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
              <span>Loading schedules…</span>
            </div>
          ) : schedules.length === 0 ? (
            <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">
              No recurring schedules found. Open any validated pipeline in{' '}
              <Link
                to="/pipelines"
                className="font-medium text-emerald-700 hover:underline dark:text-emerald-400"
              >
                Pipelines
              </Link>{' '}
              to configure one.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-zinc-200 bg-zinc-50/70 text-[11px] text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                    <th className="px-4 py-2.5 font-medium">Pipeline</th>
                    <th className="px-3 py-2.5 font-medium">Schedule</th>
                    <th className="px-3 py-2.5 font-medium">Status</th>
                    <th className="px-3 py-2.5 font-medium">Next Run</th>
                    <th className="px-3 py-2.5 font-medium">Last Outcome</th>
                    <th className="px-4 py-2.5 text-right font-medium">
                      Actions
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
                  {schedules.map((s) => {
                    const lastRunDisp = s.lastRunStatus
                      ? getRunStatusDisplay(s.lastRunStatus)
                      : null
                    return (
                      <tr
                        key={s.id}
                        className="hover:bg-zinc-50/70 dark:hover:bg-zinc-950/40"
                      >
                        <td className="px-4 py-2.5">
                          <Link
                            to={`/pipelines/${s.pipelineId}`}
                            className="font-medium text-zinc-900 hover:text-emerald-700 hover:underline dark:text-zinc-100 dark:hover:text-emerald-400"
                          >
                            {s.pipelineName ?? s.pipelineId.slice(0, 8)}
                          </Link>
                          <div className="mt-0.5 text-[11px] text-zinc-500">
                            {s.pipelineStatus ?? 'unknown'} • v{s.scheduleVersion}
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="font-medium text-zinc-800 dark:text-zinc-200">
                            {s.description}
                          </div>
                          <div className="mt-0.5 font-mono text-[11px] text-zinc-500">
                            {s.misfirePolicy} • {s.overlapPolicy}
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <Badge tone={s.isEnabled ? 'emerald' : 'amber'} dot>
                            {s.isEnabled ? 'Enabled' : 'Disabled'}
                          </Badge>
                        </td>
                        <td className="px-3 py-2.5 text-zinc-700 dark:text-zinc-300">
                          {s.isEnabled && s.nextRunAt
                            ? formatPipelineTimestamp(s.nextRunAt)
                            : 'Paused'}
                        </td>
                        <td className="px-3 py-2.5">
                          {s.lastRunId && lastRunDisp ? (
                            <Link
                              to={`/runs/${s.lastRunId}`}
                              className="inline-flex items-center gap-1 hover:underline"
                            >
                              <Badge tone={lastRunDisp.tone}>
                                {lastRunDisp.label}
                              </Badge>
                              <ExternalLink className="h-3 w-3 text-zinc-400" />
                            </Link>
                          ) : s.lastJobStatus ? (
                            <Badge
                              tone={
                                getScheduledJobStatusDisplay(s.lastJobStatus)
                                  .tone
                              }
                            >
                              {
                                getScheduledJobStatusDisplay(s.lastJobStatus)
                                  .label
                              }
                            </Badge>
                          ) : (
                            <span className="text-zinc-400">—</span>
                          )}
                        </td>
                        <td className="px-4 py-2.5 text-right">
                          <div className="inline-flex items-center gap-1.5">
                            {canWriteSchedules && (
                              <Button
                                variant="secondary"
                                size="sm"
                                disabled={togglingId === s.id}
                                onClick={() => void handleToggle(s)}
                                className="h-7 px-2 text-[11px] dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                              >
                                <Power className="h-3 w-3" />
                                <span>{s.isEnabled ? 'Disable' : 'Enable'}</span>
                              </Button>
                            )}
                            <Link
                              to={`/pipelines/${s.pipelineId}`}
                              className="inline-flex h-7 items-center rounded border border-zinc-200 px-2 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
                            >
                              {canWriteSchedules ? 'Manage' : 'View'}
                            </Link>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}

          {totalSchedules > PAGE_SIZE && (
            <div className="flex items-center justify-between border-t border-zinc-200 px-4 py-2.5 text-xs text-zinc-600 dark:border-zinc-800 dark:text-zinc-400">
              <span>
                Showing {offset + 1}–
                {Math.min(offset + PAGE_SIZE, totalSchedules)} of{' '}
                {totalSchedules}
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                  className="h-7 px-2 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                  <span>Previous</span>
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={offset + PAGE_SIZE >= totalSchedules}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                  className="h-7 px-2 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  <span>Next</span>
                  <ChevronRight className="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-emerald-600" aria-hidden="true" />
            <CardTitle className="dark:text-zinc-100">
              Recent Scheduled Occurrence Jobs
            </CardTitle>
            <Badge tone="zinc">{jobs.length}</Badge>
          </div>
          <span className="inline-flex items-center gap-1 text-[11px] text-zinc-500">
            <Clock className="h-3 w-3" />
            <span>Auto-refreshes when visible</span>
          </span>
        </CardHeader>
        <CardContent className="p-0">
          {jobs.length === 0 ? (
            <div className="px-4 py-6 text-center text-xs text-zinc-500">
              No scheduled occurrence jobs recorded yet.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-zinc-200 bg-zinc-50/70 text-[11px] text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                    <th className="px-4 py-2 font-medium">Pipeline</th>
                    <th className="px-3 py-2 font-medium">Scheduled For</th>
                    <th className="px-3 py-2 font-medium">Job Status</th>
                    <th className="px-3 py-2 font-medium">Sync Run</th>
                    <th className="px-4 py-2 font-medium">Reason</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
                  {jobs.map((job) => {
                    const jb = getScheduledJobStatusDisplay(job.jobStatus)
                    const rb = job.syncRunStatus
                      ? getRunStatusDisplay(job.syncRunStatus)
                      : null
                    return (
                      <tr key={job.id}>
                        <td className="px-4 py-2 font-medium text-zinc-900 dark:text-zinc-100">
                          <Link
                            to={`/pipelines/${job.pipelineId}`}
                            className="hover:underline"
                          >
                            {job.pipelineName ?? job.pipelineId.slice(0, 8)}
                          </Link>
                        </td>
                        <td className="px-3 py-2 font-mono text-zinc-700 dark:text-zinc-300">
                          {formatPipelineTimestamp(job.scheduledFor)}
                        </td>
                        <td className="px-3 py-2">
                          <Badge tone={jb.tone}>{jb.label}</Badge>
                        </td>
                        <td className="px-3 py-2">
                          {job.syncRunId ? (
                            <Link
                              to={`/runs/${job.syncRunId}`}
                              className="inline-flex items-center gap-1 font-mono text-emerald-700 hover:underline dark:text-emerald-400"
                            >
                              <span>{job.syncRunId.slice(0, 8)}</span>
                              {rb && <Badge tone={rb.tone}>{rb.label}</Badge>}
                            </Link>
                          ) : (
                            <span className="text-zinc-400">—</span>
                          )}
                        </td>
                        <td className="px-4 py-2 text-zinc-600 dark:text-zinc-400">
                          {job.reasonMessage ?? job.reasonCode ?? '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
