import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Activity,
  AlertCircle,
  ArrowUpDown,
  ChevronLeft,
  ChevronRight,
  Clock,
  ExternalLink,
  Loader2,
  RefreshCw,
  Search,
  ShieldAlert,
  Trash2,
} from 'lucide-react'
import {
  ConnectorBreakdownList,
  StatusDistributionBar,
  TrendActivityChart,
} from '../components/monitoring/MonitoringMetricsCharts.tsx'
import { formatPipelineTimestamp } from '../components/pipelines/pipelineHelpers.ts'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  formatRatePercent,
  formatRunDuration,
  formatThroughput,
  getRunStatusDisplay,
  isRunStatusActive,
} from '../components/pipelines/runHelpers.ts'
import { Badge } from '../components/ui/Badge.tsx'
import { Button } from '../components/ui/Button.tsx'
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from '../components/ui/Card.tsx'
import {
  cleanupExecutionLogs,
  getGlobalMonitoringMetrics,
  listGlobalRuns,
} from '../services/monitoringService.ts'
import { listPipelines } from '../services/pipelineService.ts'
import { getSchedulerStatus } from '../services/scheduleService.ts'
import { RunApiClientError } from '../services/runService.ts'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { PERMISSIONS } from '../types/auth.ts'
import type { ConnectorType } from '../types/dashboard.ts'
import type {
  GlobalMonitoringMetricsResponse,
  LogRetentionCleanupResponse,
  RunSortField,
  SortOrder,
} from '../types/monitoring.ts'
import type { PipelineRecord, PipelineSyncMode } from '../types/pipeline.ts'
import type {
  SyncRunRecord,
  SyncRunStatus,
  SyncRunTriggerType,
} from '../types/run.ts'
import type { SchedulerHealthResponse } from '../types/schedule.ts'

const PAGE_SIZE = 25
const BACKGROUND_MONITOR_POLL_MS = 4_000

type DateWindowPreset = 'all' | '24h' | '7d' | '30d'

const DATE_PRESET_HOURS: Record<Exclude<DateWindowPreset, 'all'>, number> = {
  '24h': 24,
  '7d': 168,
  '30d': 720,
}

export function RunMonitoringPage() {
  const { hasPermission } = useAuth()
  const canManageRetention = hasPermission(PERMISSIONS.MONITORING_RETENTION)
  const [windowHours, setWindowHours] = useState<number>(168)
  const [pipelineFilter, setPipelineFilter] = useState<string>('')
  const [statusFilter, setStatusFilter] = useState<SyncRunStatus | ''>('')
  const [connectorFilter, setConnectorFilter] = useState<ConnectorType | ''>('')
  const [syncModeFilter, setSyncModeFilter] = useState<PipelineSyncMode | ''>('')
  const [triggerTypeFilter, setTriggerTypeFilter] = useState<
    SyncRunTriggerType | ''
  >('')
  const [datePreset, setDatePreset] = useState<DateWindowPreset>('all')
  const [searchQuery, setSearchQuery] = useState<string>('')
  const [sortBy, setSortBy] = useState<RunSortField>('created_at')
  const [sortOrder, setSortOrder] = useState<SortOrder>('desc')
  const [offset, setOffset] = useState<number>(0)

  const [pipelines, setPipelines] = useState<PipelineRecord[]>([])
  const [runs, setRuns] = useState<SyncRunRecord[]>([])
  const [totalRuns, setTotalRuns] = useState<number>(0)
  const [metrics, setMetrics] =
    useState<GlobalMonitoringMetricsResponse | null>(null)
  const [schedulerHealth, setSchedulerHealth] =
    useState<SchedulerHealthResponse | null>(null)

  const [isLoading, setIsLoading] = useState<boolean>(true)
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false)
  const [error, setError] = useState<string | null>(null)

  const [showRetentionPanel, setShowRetentionPanel] = useState<boolean>(false)
  const [retentionDays, setRetentionDays] = useState<number>(30)
  const [retentionLimit, setRetentionLimit] = useState<number>(5000)
  const [retentionBusy, setRetentionBusy] = useState<boolean>(false)
  const [retentionError, setRetentionError] = useState<string | null>(null)
  const [retentionResult, setRetentionResult] =
    useState<LogRetentionCleanupResponse | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const loadedOnceRef = useRef<boolean>(false)
  const inFlightRef = useRef<boolean>(false)
  const requestSeqRef = useRef<number>(0)

  const startAtIso = useMemo(() => {
    if (datePreset === 'all') return undefined
    const hours = DATE_PRESET_HOURS[datePreset]
    return new Date(Date.now() - hours * 3600 * 1000).toISOString()
  }, [datePreset])

  useEffect(() => {
    const controller = new AbortController()
    void listPipelines(
      { includeArchived: true, limit: 200 },
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) {
          setPipelines(res.items)
        }
      })
      .catch(() => {
        // Non-blocking: pipeline filter dropdown degrades gracefully if unavailable.
      })
    return () => controller.abort()
  }, [])

  const loadMonitoringData = useCallback(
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
        const [runsRes, metricsRes, schedHealthRes] = await Promise.all([
          listGlobalRuns(
            {
              pipelineId: pipelineFilter || undefined,
              status: statusFilter || undefined,
              connectorType: connectorFilter || undefined,
              syncMode: syncModeFilter || undefined,
              triggerType: triggerTypeFilter || undefined,
              startAt: startAtIso,
              q: searchQuery.trim() || undefined,
              sortBy,
              sortOrder,
              limit: PAGE_SIZE,
              offset,
            },
            { signal: controller.signal },
          ),
          getGlobalMonitoringMetrics(
            {
              windowHours,
              pipelineId: pipelineFilter || undefined,
              connectorType: connectorFilter || undefined,
              syncMode: syncModeFilter || undefined,
              triggerType: triggerTypeFilter || undefined,
            },
            { signal: controller.signal },
          ),
          getSchedulerStatus({ signal: controller.signal }).catch(() => null),
        ])

        if (seq !== requestSeqRef.current || controller.signal.aborted) return
        loadedOnceRef.current = true
        setRuns(runsRes.items)
        setTotalRuns(runsRes.total)
        setMetrics(metricsRes)
        if (schedHealthRes) {
          setSchedulerHealth(schedHealthRes)
        }
        setError(null)
      } catch (err) {
        if (seq !== requestSeqRef.current) return
        if (err instanceof RunApiClientError && err.isAborted) return
        setError(
          err instanceof Error
            ? err.message
            : 'Unable to load execution monitoring data.',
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
    [
      pipelineFilter,
      statusFilter,
      connectorFilter,
      syncModeFilter,
      triggerTypeFilter,
      startAtIso,
      searchQuery,
      sortBy,
      sortOrder,
      offset,
      windowHours,
    ],
  )

  useEffect(() => {
    void loadMonitoringData()
    return () => {
      abortRef.current?.abort()
    }
  }, [loadMonitoringData])

  const hasActiveRuns = useMemo(
    () => runs.some((item) => isRunStatusActive(item.status)),
    [runs],
  )

  useEffect(() => {
    const intervalMs = hasActiveRuns
      ? ACTIVE_RUN_POLL_INTERVAL_MS
      : BACKGROUND_MONITOR_POLL_MS
    const tick = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      void loadMonitoringData({ silent: true })
    }
    const timer = window.setInterval(tick, intervalMs)
    const onVisibility = () => {
      if (!document.hidden) {
        void loadMonitoringData({ silent: true })
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [hasActiveRuns, loadMonitoringData])

  const handleRetentionCleanup = async (dryRun: boolean) => {
    setRetentionBusy(true)
    setRetentionError(null)
    try {
      const res = await cleanupExecutionLogs({
        retentionDays,
        dryRun,
        batchLimit: retentionLimit,
      })
      setRetentionResult(res)
    } catch (err) {
      setRetentionError(
        err instanceof Error
          ? err.message
          : 'Failed to execute log retention cleanup.',
      )
    } finally {
      setRetentionBusy(false)
    }
  }

  const clearAllFilters = () => {
    setPipelineFilter('')
    setStatusFilter('')
    setConnectorFilter('')
    setSyncModeFilter('')
    setTriggerTypeFilter('')
    setDatePreset('all')
    setSearchQuery('')
    setOffset(0)
  }

  const hasFilters = Boolean(
    pipelineFilter ||
      statusFilter ||
      connectorFilter ||
      syncModeFilter ||
      triggerTypeFilter ||
      datePreset !== 'all' ||
      searchQuery.trim(),
  )

  const pipelineNamesById = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of pipelines) {
      map.set(p.id, p.name)
    }
    return map
  }, [pipelines])

  const activeCount = metrics
    ? metrics.statusCounts.pending +
      metrics.statusCounts.running +
      metrics.statusCounts.retrying +
      metrics.statusCounts.recovering
    : 0

  const currentPage = Math.floor(offset / PAGE_SIZE) + 1
  const totalPages = Math.max(1, Math.ceil(totalRuns / PAGE_SIZE))

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2.5">
            <h1 className="text-xl font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">
              Run Monitor &amp; Execution History
            </h1>
            {activeCount > 0 && (
              <Badge tone="emerald" dot>
                {activeCount} Active
              </Badge>
            )}
            {schedulerHealth && (
              <Link to="/schedules">
                <Badge
                  tone={
                    schedulerHealth.workerRunning &&
                    schedulerHealth.databaseHealthy
                      ? 'sky'
                      : 'rose'
                  }
                  dot
                >
                  Scheduler:{' '}
                  {schedulerHealth.workerRunning &&
                  schedulerHealth.databaseHealthy
                    ? `${schedulerHealth.enabledScheduleCount} Enabled`
                    : !schedulerHealth.databaseHealthy
                      ? 'DB Unavailable'
                      : 'Stopped'}
                </Badge>
              </Link>
            )}
          </div>
          <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">
            Global execution observability, throughput metrics, lifecycle diagnostics, and retention controls.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label htmlFor="global-metrics-window" className="sr-only">
            Metrics window
          </label>
          <select
            id="global-metrics-window"
            value={windowHours}
            onChange={(e) => setWindowHours(Number(e.target.value))}
            className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <option value={24}>Metrics: Last 24h</option>
            <option value={168}>Metrics: Last 7d</option>
            <option value={720}>Metrics: Last 30d</option>
          </select>

          {canManageRetention && (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setShowRetentionPanel((prev) => !prev)}
              className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Log Retention</span>
            </Button>
          )}

          <Button
            variant="secondary"
            size="sm"
            disabled={isLoading || isRefreshing}
            onClick={() => void loadMonitoringData()}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isLoading || isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
        </div>
      </div>

      {canManageRetention && showRetentionPanel && (
        <Card className="border-zinc-200 dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="px-4 py-3 dark:border-zinc-800">
            <CardTitle className="dark:text-zinc-100">
              Execution Log Retention Policy &amp; Cleanup
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3 p-4 text-xs">
            <p className="text-zinc-600 dark:text-zinc-400">
              Deletes structured logs older than the configured retention age in bounded batches. Active runs (pending, running, retrying, recovering) are always protected from deletion.
            </p>
            <div className="flex flex-wrap items-end gap-3">
              <div>
                <label
                  htmlFor="retention-days-input"
                  className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
                >
                  Retention Days
                </label>
                <input
                  id="retention-days-input"
                  type="number"
                  min={1}
                  max={3650}
                  value={retentionDays}
                  onChange={(e) =>
                    setRetentionDays(Math.max(1, Number(e.target.value) || 30))
                  }
                  className="h-8 w-28 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div>
                <label
                  htmlFor="retention-limit-input"
                  className="mb-1 block text-[11px] font-medium text-zinc-600 dark:text-zinc-400"
                >
                  Batch Limit
                </label>
                <input
                  id="retention-limit-input"
                  type="number"
                  min={100}
                  max={50000}
                  value={retentionLimit}
                  onChange={(e) =>
                    setRetentionLimit(
                      Math.max(100, Number(e.target.value) || 5000),
                    )
                  }
                  className="h-8 w-32 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <Button
                variant="secondary"
                size="sm"
                disabled={retentionBusy}
                onClick={() => void handleRetentionCleanup(true)}
                className="dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                {retentionBusy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Clock className="h-3.5 w-3.5" />
                )}
                <span>Preview Eligible (Dry Run)</span>
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={retentionBusy}
                onClick={() => void handleRetentionCleanup(false)}
                className="border-rose-300 text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:bg-zinc-950 dark:text-rose-400"
              >
                <Trash2 className="h-3.5 w-3.5" />
                <span>Delete Expired Logs</span>
              </Button>
            </div>

            {retentionError && (
              <div
                role="alert"
                className="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
              >
                {retentionError}
              </div>
            )}

            {retentionResult && (
              <div
                data-testid="retention-result-banner"
                className="rounded border border-emerald-200 bg-emerald-50 px-3 py-2 text-emerald-900 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200"
              >
                <strong>
                  {retentionResult.dryRun ? 'Dry-Run Preview' : 'Cleanup Complete'}:
                </strong>{' '}
                Eligible rows: <span className="font-mono">{retentionResult.eligibleCount}</span> • Deleted:{' '}
                <span className="font-mono">{retentionResult.deletedCount}</span> • Active runs protected:{' '}
                <span className="font-mono">{retentionResult.activeRunsProtected}</span> • Cutoff:{' '}
                {formatPipelineTimestamp(retentionResult.cutoffTimestamp)}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {error && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {metrics && (
        <>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardContent className="p-3.5">
                <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                  Total Runs ({windowHours <= 48 ? `${windowHours}h` : `${Math.round(windowHours / 24)}d`})
                </div>
                <div
                  data-testid="global-kpi-total-runs"
                  className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100"
                >
                  {metrics.statusCounts.total}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  {metrics.statusCounts.completed} OK • {metrics.statusCounts.failed} Failed
                  {(metrics.scheduledRuns ?? 0) > 0
                    ? ` • ${metrics.scheduledRuns} Sched`
                    : ''}
                </div>
              </CardContent>
            </Card>

            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardContent className="p-3.5">
                <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                  Success / Failure Rate
                </div>
                <div
                  data-testid="global-kpi-success-rate"
                  className="mt-1 font-mono text-lg font-semibold text-emerald-700 dark:text-emerald-400"
                >
                  {formatRatePercent(metrics.successRatePercent)}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  Fail rate: {formatRatePercent(metrics.failureRatePercent)}
                </div>
              </CardContent>
            </Card>

            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardContent className="p-3.5">
                <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                  P50 / P95 Duration
                </div>
                <div className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100">
                  {formatRunDuration(
                    metrics.p50DurationMs !== null
                      ? Math.round(metrics.p50DurationMs)
                      : null,
                  )}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  P95:{' '}
                  {formatRunDuration(
                    metrics.p95DurationMs !== null
                      ? Math.round(metrics.p95DurationMs)
                      : null,
                  )}
                </div>
              </CardContent>
            </Card>

            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardContent className="p-3.5">
                <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                  Rows Committed
                </div>
                <div
                  data-testid="global-kpi-rows-committed"
                  className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100"
                >
                  {metrics.totalRowsCommitted.toLocaleString()}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  {formatThroughput(metrics.rowsPerSecond, 'rows/s')}
                </div>
              </CardContent>
            </Card>

            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardContent className="p-3.5">
                <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                  Retries / Recoveries
                </div>
                <div className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-100">
                  {metrics.totalRetryAttempts} / {metrics.totalRecoveries}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  Intervention: {metrics.statusCounts.interventionRequired}
                  {metrics.avgDispatchDelayMs !== null &&
                  metrics.avgDispatchDelayMs !== undefined
                    ? ` • Avg delay ${formatRunDuration(Math.round(metrics.avgDispatchDelayMs))}`
                    : ''}
                </div>
              </CardContent>
            </Card>
          </div>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <StatusDistributionBar counts={metrics.statusCounts} />
            <TrendActivityChart
              buckets={metrics.recentTrend}
              windowHours={metrics.windowHours}
            />
          </div>

          <ConnectorBreakdownList items={metrics.connectorBreakdown} />
        </>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader className="flex flex-col gap-3 px-4 py-3 dark:border-zinc-800">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Activity
                className="h-4 w-4 text-emerald-600"
                aria-hidden="true"
              />
              <CardTitle className="dark:text-zinc-100">
                Global Sync Run History
              </CardTitle>
              <Badge tone="zinc">{totalRuns}</Badge>
            </div>
            {hasFilters && (
              <Button
                variant="ghost"
                size="sm"
                onClick={clearAllFilters}
                className="text-xs text-zinc-600 dark:text-zinc-300"
              >
                Clear Filters
              </Button>
            )}
          </div>

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-6">
            <div className="relative lg:col-span-2">
              <Search
                className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-zinc-400"
                aria-hidden="true"
              />
              <input
                type="search"
                aria-label="Search runs by pipeline, object, or run ID"
                placeholder="Search pipeline, object, or run ID…"
                value={searchQuery}
                onChange={(e) => {
                  setSearchQuery(e.target.value)
                  setOffset(0)
                }}
                className="h-8 w-full rounded-md border border-zinc-200 bg-white pr-3 pl-8 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <select
              aria-label="Filter by pipeline"
              value={pipelineFilter}
              onChange={(e) => {
                setPipelineFilter(e.target.value)
                setOffset(0)
              }}
              className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="">All Pipelines</option>
              {pipelines.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>

            <select
              aria-label="Filter by run status"
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as SyncRunStatus | '')
                setOffset(0)
              }}
              className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="">All Statuses</option>
              <option value="pending">Pending</option>
              <option value="running">Running</option>
              <option value="retrying">Retrying</option>
              <option value="recovering">Recovering</option>
              <option value="completed">Completed</option>
              <option value="failed">Failed</option>
              <option value="cancelled">Cancelled</option>
              <option value="intervention_required">
                Intervention Required
              </option>
            </select>

            <select
              aria-label="Filter by connector type"
              value={connectorFilter}
              onChange={(e) => {
                setConnectorFilter(e.target.value as ConnectorType | '')
                setOffset(0)
              }}
              className="h-8 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="">All Connectors</option>
              <option value="PostgreSQL">PostgreSQL</option>
              <option value="MongoDB">MongoDB</option>
              <option value="MySQL">MySQL</option>
              <option value="REST API">REST API</option>
              <option value="CSV">CSV</option>
              <option value="JSON">JSON</option>
            </select>

            <div className="flex gap-2">
              <select
                aria-label="Filter by sync mode"
                value={syncModeFilter}
                onChange={(e) => {
                  setSyncModeFilter(e.target.value as PipelineSyncMode | '')
                  setOffset(0)
                }}
                className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="">All Modes</option>
                <option value="full">Full Load</option>
                <option value="incremental">Incremental</option>
              </select>

              <select
                aria-label="Filter by trigger type"
                value={triggerTypeFilter}
                onChange={(e) => {
                  setTriggerTypeFilter(
                    e.target.value as SyncRunTriggerType | '',
                  )
                  setOffset(0)
                }}
                className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="">All Triggers</option>
                <option value="scheduled">Scheduled</option>
                <option value="manual">Manual</option>
              </select>

              <select
                aria-label="Filter by date range"
                value={datePreset}
                onChange={(e) => {
                  setDatePreset(e.target.value as DateWindowPreset)
                  setOffset(0)
                }}
                className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="all">All Dates</option>
                <option value="24h">Last 24h</option>
                <option value="7d">Last 7d</option>
                <option value="30d">Last 30d</option>
              </select>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-zinc-500 dark:text-zinc-400">
            <div className="flex items-center gap-2">
              <ArrowUpDown className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Sort by:</span>
              <select
                aria-label="Sort runs by field"
                value={sortBy}
                onChange={(e) => {
                  setSortBy(e.target.value as RunSortField)
                  setOffset(0)
                }}
                className="h-7 rounded border border-zinc-200 bg-white px-2 text-[11px] text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="created_at">Created Time</option>
                <option value="started_at">Started Time</option>
                <option value="duration_ms">Duration</option>
              </select>
              <select
                aria-label="Sort order"
                value={sortOrder}
                onChange={(e) => {
                  setSortOrder(e.target.value as SortOrder)
                  setOffset(0)
                }}
                className="h-7 rounded border border-zinc-200 bg-white px-2 text-[11px] text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="desc">Newest / Longest First</option>
                <option value="asc">Oldest / Shortest First</option>
              </select>
            </div>
            <span>
              Page {currentPage} of {totalPages}
            </span>
          </div>
        </CardHeader>

        <CardContent className="p-0">
          {isLoading && runs.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-10 text-xs text-zinc-500">
              <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
              <span>Loading execution history…</span>
            </div>
          ) : runs.length === 0 ? (
            <div className="px-4 py-10 text-center text-xs text-zinc-500 dark:text-zinc-400">
              {hasFilters
                ? 'No sync runs match the active filters.'
                : 'No sync runs recorded yet. Trigger a pipeline run from Pipelines to see execution monitoring.'}
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-zinc-200 bg-zinc-50/70 text-[11px] font-medium text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                    <th className="px-4 py-2.5">Pipeline &amp; Run</th>
                    <th className="px-3 py-2.5">Flow</th>
                    <th className="px-3 py-2.5">Mode</th>
                    <th className="px-3 py-2.5">Status</th>
                    <th className="px-3 py-2.5 text-right">Rows</th>
                    <th className="px-3 py-2.5 text-right">Batches</th>
                    <th className="px-3 py-2.5 text-right">Duration</th>
                    <th className="px-4 py-2.5 text-right">Inspect</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
                  {runs.map((run) => {
                    const statusDisp = getRunStatusDisplay(run.status)
                    const pName =
                      pipelineNamesById.get(run.pipelineId) ??
                      `Pipeline ${run.pipelineId.slice(0, 8)}`
                    const committed =
                      run.counters.rowsInserted + run.counters.rowsUpdated
                    return (
                      <tr
                        key={run.id}
                        className="hover:bg-zinc-50/70 dark:hover:bg-zinc-950/40"
                      >
                        <td className="px-4 py-2.5">
                          <Link
                            to={`/pipelines/${run.pipelineId}`}
                            className="font-medium text-zinc-900 hover:text-emerald-700 hover:underline dark:text-zinc-100 dark:hover:text-emerald-400"
                          >
                            {pName}
                          </Link>
                          <div className="mt-0.5 flex flex-wrap items-center gap-2 font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
                            <Link
                              to={`/runs/${run.id}`}
                              className="hover:text-emerald-700 hover:underline dark:hover:text-emerald-400"
                            >
                              {run.id.slice(0, 8)}
                            </Link>
                            <span>•</span>
                            <span className="font-sans">
                              {formatPipelineTimestamp(run.createdAt)}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-2.5 font-mono text-[11px] text-zinc-700 dark:text-zinc-300">
                          {run.sourceConnectorType ?? 'src'}:
                          {run.sourceObjectKey} →{' '}
                          {run.destinationConnectorType ?? 'dst'}:
                          {run.destinationObjectKey}
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex flex-wrap items-center gap-1">
                            <Badge tone="zinc">{run.syncMode}</Badge>
                            <Badge
                              tone={
                                run.triggerType === 'scheduled' ? 'sky' : 'zinc'
                              }
                            >
                              {run.triggerType === 'scheduled'
                                ? 'Scheduled'
                                : 'Manual'}
                            </Badge>
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge tone={statusDisp.tone} dot={statusDisp.dot}>
                              {statusDisp.label}
                            </Badge>
                            {(run.retryAttempt ?? 0) > 0 && (
                              <span className="font-mono text-[10px] text-amber-700 dark:text-amber-300">
                                R{run.retryAttempt}
                              </span>
                            )}
                            {(run.recoveryCount ?? 0) > 0 && (
                              <span className="font-mono text-[10px] text-sky-700 dark:text-sky-300">
                                Rec{run.recoveryCount}
                              </span>
                            )}
                            {run.status === 'intervention_required' && (
                              <ShieldAlert
                                className="h-3.5 w-3.5 text-amber-600"
                                aria-label="Requires intervention"
                              />
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-2.5 text-right font-mono text-zinc-800 dark:text-zinc-200">
                          <div>{committed.toLocaleString()}</div>
                          <div className="text-[10px] text-zinc-500">
                            ext {run.counters.rowsExtracted.toLocaleString()}
                            {run.counters.rowsFailed > 0
                              ? ` • err ${run.counters.rowsFailed}`
                              : ''}
                          </div>
                        </td>
                        <td className="px-3 py-2.5 text-right font-mono text-zinc-700 dark:text-zinc-300">
                          {run.counters.batchesCompleted}
                        </td>
                        <td className="px-3 py-2.5 text-right font-mono text-zinc-700 dark:text-zinc-300">
                          {formatRunDuration(run.durationMs)}
                        </td>
                        <td className="px-4 py-2.5 text-right">
                          <Link
                            to={`/runs/${run.id}`}
                            className="inline-flex items-center gap-1 rounded border border-zinc-200 px-2 py-1 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
                          >
                            <span>Inspect</span>
                            <ExternalLink className="h-3 w-3" aria-hidden="true" />
                          </Link>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}

          {totalRuns > PAGE_SIZE && (
            <div className="flex items-center justify-between border-t border-zinc-200 px-4 py-2.5 text-xs text-zinc-600 dark:border-zinc-800 dark:text-zinc-400">
              <span>
                Showing {offset + 1}–{Math.min(offset + PAGE_SIZE, totalRuns)} of{' '}
                {totalRuns} runs
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                  className="h-7 px-2 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Previous</span>
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={offset + PAGE_SIZE >= totalRuns}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                  className="h-7 px-2 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  <span>Next</span>
                  <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
