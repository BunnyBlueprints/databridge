import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertCircle } from 'lucide-react'
import { ActivityFeed } from '../components/dashboard/ActivityFeed'
import { ConnectionsOverview } from '../components/dashboard/ConnectionsOverview'
import { DashboardHeader } from '../components/dashboard/DashboardHeader'
import { MetricCard } from '../components/dashboard/MetricCard'
import { QuickActions } from '../components/dashboard/QuickActions'
import { RecentSyncJobs } from '../components/dashboard/RecentSyncJobs'
import { SyncActivityChart } from '../components/dashboard/SyncActivityChart'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  formatRatePercent,
} from '../components/pipelines/runHelpers'
import { listConnections } from '../services/connectionService'
import {
  getGlobalMonitoringMetrics,
  listGlobalRuns,
} from '../services/monitoringService'
import { listPipelines } from '../services/pipelineService'
import { getSchedulerStatus, listSchedules } from '../services/scheduleService'
import { isAbortError } from '../services/apiClientUtils'
import type { Connection } from '../types/connection'
import {
  DATE_RANGE_OPTIONS,
  type DateRangeKey,
  type KpiMetricData,
  type SyncActivityPoint,
} from '../types/dashboard'
import type { GlobalMonitoringMetricsResponse } from '../types/monitoring'
import type { PipelineRecord } from '../types/pipeline'
import type { SyncRunRecord } from '../types/run'
import type { SchedulerHealthResponse } from '../types/schedule'

function formatTimeLabel(date: Date): string {
  return date.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

export function DashboardPage() {
  const [dateRange, setDateRange] = useState<DateRangeKey>('7d')
  const [connections, setConnections] = useState<Connection[]>([])
  const [totalConnections, setTotalConnections] = useState<number>(0)
  const [pipelines, setPipelines] = useState<PipelineRecord[]>([])
  const [totalPipelines, setTotalPipelines] = useState<number>(0)
  const [enabledScheduleCount, setEnabledScheduleCount] = useState<number>(0)
  const [schedulerHealth, setSchedulerHealth] =
    useState<SchedulerHealthResponse | null>(null)
  const [metrics, setMetrics] =
    useState<GlobalMonitoringMetricsResponse | null>(null)
  const [recentRuns, setRecentRuns] = useState<SyncRunRecord[]>([])

  const [isLoading, setIsLoading] = useState<boolean>(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [lastRefreshedLabel, setLastRefreshedLabel] = useState<string | null>(
    null,
  )

  const inFlightRef = useRef<boolean>(false)
  const requestSeqRef = useRef<number>(0)
  const abortRef = useRef<AbortController | null>(null)

  const windowHours =
    DATE_RANGE_OPTIONS.find((opt) => opt.key === dateRange)?.windowHours ?? 168

  const loadDashboard = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (opts?.silent && inFlightRef.current) return
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const seq = ++requestSeqRef.current
      inFlightRef.current = true
      if (!opts?.silent) {
        setIsLoading(true)
      }

      try {
        const [
          connRes,
          pipeRes,
          schedRes,
          healthRes,
          metricsRes,
          runsRes,
        ] = await Promise.allSettled([
          listConnections({ limit: 50 }, { signal: controller.signal }),
          listPipelines(
            { limit: 50, includeArchived: false },
            { signal: controller.signal },
          ),
          listSchedules(
            { isEnabled: true, limit: 50 },
            { signal: controller.signal },
          ),
          getSchedulerStatus({ signal: controller.signal }),
          getGlobalMonitoringMetrics(
            { windowHours },
            { signal: controller.signal },
          ),
          listGlobalRuns(
            { limit: 15, sortBy: 'created_at', sortOrder: 'desc' },
            { signal: controller.signal },
          ),
        ])

        if (seq !== requestSeqRef.current || controller.signal.aborted) return

        const errors: string[] = []
        if (connRes.status === 'fulfilled') {
          setConnections(connRes.value.items)
          setTotalConnections(connRes.value.total)
        } else if (!isAbortError(connRes.reason)) {
          errors.push('connections')
        }

        if (pipeRes.status === 'fulfilled') {
          setPipelines(pipeRes.value.items)
          setTotalPipelines(pipeRes.value.total)
        } else if (!isAbortError(pipeRes.reason)) {
          errors.push('pipelines')
        }

        if (schedRes.status === 'fulfilled') {
          setEnabledScheduleCount(schedRes.value.total)
        }

        if (healthRes.status === 'fulfilled') {
          setSchedulerHealth(healthRes.value)
          setEnabledScheduleCount(healthRes.value.enabledScheduleCount)
        } else if (!isAbortError(healthRes.reason)) {
          errors.push('scheduler status')
        }

        if (metricsRes.status === 'fulfilled') {
          setMetrics(metricsRes.value)
        } else if (!isAbortError(metricsRes.reason)) {
          errors.push('monitoring metrics')
        }

        if (runsRes.status === 'fulfilled') {
          setRecentRuns(runsRes.value.items)
        } else if (!isAbortError(runsRes.reason)) {
          errors.push('recent runs')
        }

        if (errors.length > 0 && errors.length >= 4) {
          setLoadError(
            `Unable to load dashboard telemetry (${errors.join(', ')}). Check API connectivity.`,
          )
        } else {
          setLoadError(null)
        }
        setLastRefreshedLabel(formatTimeLabel(new Date()))
      } finally {
        if (seq === requestSeqRef.current) {
          inFlightRef.current = false
          if (!controller.signal.aborted) {
            setIsLoading(false)
          }
        }
      }
    },
    [windowHours],
  )

  useEffect(() => {
    void loadDashboard()
    return () => abortRef.current?.abort()
  }, [loadDashboard])

  const activeExecutionsCount = useMemo(() => {
    if (!metrics) return 0
    const sc = metrics.statusCounts
    return sc.pending + sc.running + sc.retrying + sc.recovering
  }, [metrics])

  useEffect(() => {
    const intervalMs = activeExecutionsCount > 0 ? ACTIVE_RUN_POLL_INTERVAL_MS : 10_000
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      void loadDashboard({ silent: true })
    }, intervalMs)
    const onVisibility = () => {
      if (typeof document !== 'undefined' && !document.hidden) {
        void loadDashboard({ silent: true })
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [activeExecutionsCount, loadDashboard])

  const trendPoints: SyncActivityPoint[] = useMemo(() => {
    const buckets = metrics?.recentTrend ?? []
    return buckets.map((b) => {
      const dt = new Date(b.bucketStart)
      const label = Number.isNaN(dt.getTime())
        ? b.bucketStart
        : dateRange === '24h'
          ? dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
          : dt.toLocaleDateString([], { month: 'short', day: 'numeric' })
      return {
        label,
        fullLabel: Number.isNaN(dt.getTime())
          ? b.bucketStart
          : dt.toLocaleString(),
        successfulSyncs: b.completedRuns,
        failedSyncs: b.failedRuns,
        recordsProcessed: b.rowsProcessed,
      }
    })
  }, [metrics, dateRange])

  const kpis: KpiMetricData[] = useMemo(() => {
    const connectedCount = connections.filter(
      (c) => c.status === 'Connected',
    ).length
    const readyCount = pipelines.filter((p) => p.status === 'ready').length
    const totalRuns = metrics?.statusCounts.total ?? 0
    const interventionCount = metrics?.statusCounts.interventionRequired ?? 0
    const committedRows = metrics?.totalRowsCommitted ?? 0
    const sparkRuns =
      trendPoints.length >= 2
        ? trendPoints.map((pt) => pt.successfulSyncs + pt.failedSyncs)
        : [0, 0]
    const sparkRows =
      trendPoints.length >= 2
        ? trendPoints.map((pt) => pt.recordsProcessed)
        : [0, 0]

    const schedulerHealthyFlag =
      schedulerHealth === null
        ? null
        : schedulerHealth.databaseHealthy &&
          (!schedulerHealth.schedulerEnabled || schedulerHealth.workerRunning)

    return [
      {
        id: 'connections',
        label: 'Total Connections',
        value: totalConnections.toLocaleString(),
        secondaryText: `${connectedCount} verified reachable`,
        indicator:
          totalConnections > 0
            ? {
                label: `${totalConnections} saved`,
                tone: connectedCount > 0 ? 'emerald' : 'neutral',
              }
            : { label: 'None added', tone: 'neutral' },
        sparkline: sparkRuns,
      },
      {
        id: 'pipelines',
        label: 'Pipelines & Schedules',
        value: totalPipelines.toLocaleString(),
        secondaryText: `${readyCount} ready · ${enabledScheduleCount} scheduled`,
        indicator: {
          label: `${enabledScheduleCount} enabled schedules`,
          tone: enabledScheduleCount > 0 ? 'emerald' : 'neutral',
        },
        sparkline: sparkRuns,
      },
      {
        id: 'active_runs',
        label: 'Active Executions',
        value: activeExecutionsCount.toLocaleString(),
        secondaryText:
          interventionCount > 0
            ? `${interventionCount} awaiting intervention`
            : `${totalRuns} runs in window`,
        indicator:
          interventionCount > 0
            ? { label: `${interventionCount} intervention`, tone: 'amber' }
            : schedulerHealthyFlag === false
              ? { label: 'Worker degraded', tone: 'rose' }
              : activeExecutionsCount > 0
                ? { label: 'Executing now', tone: 'emerald' }
                : { label: 'Idle', tone: 'neutral' },
        sparkline: sparkRuns,
      },
      {
        id: 'volume',
        label: `Committed Volume (${dateRange})`,
        value: committedRows.toLocaleString(),
        secondaryText:
          metrics && metrics.successRatePercent !== null
            ? `${formatRatePercent(metrics.successRatePercent)} run success rate`
            : 'No completed runs in window',
        indicator:
          metrics && metrics.statusCounts.failed > 0
            ? { label: `${metrics.statusCounts.failed} failed`, tone: 'rose' }
            : totalRuns > 0
              ? { label: 'Healthy outcomes', tone: 'emerald' }
              : { label: 'No runs', tone: 'neutral' },
        sparkline: sparkRows,
      },
    ]
  }, [
    connections,
    totalConnections,
    pipelines,
    totalPipelines,
    enabledScheduleCount,
    metrics,
    trendPoints,
    activeExecutionsCount,
    schedulerHealth,
    dateRange,
  ])

  const schedulerHealthyBadge =
    schedulerHealth === null
      ? null
      : schedulerHealth.databaseHealthy &&
        (!schedulerHealth.schedulerEnabled || schedulerHealth.workerRunning)

  return (
    <div className="space-y-5">
      <DashboardHeader
        dateRange={dateRange}
        onDateRangeChange={setDateRange}
        onRefresh={() => void loadDashboard()}
        isRefreshing={isLoading}
        lastRefreshedLabel={lastRefreshedLabel}
        schedulerHealthy={schedulerHealthyBadge}
      />

      {loadError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{loadError}</span>
        </div>
      )}

      <section aria-label="Key integration metrics">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {kpis.map((metric) => (
            <MetricCard key={metric.id} metric={metric} />
          ))}
        </div>
      </section>

      <section
        aria-label="Pipeline activity and connections"
        className="grid grid-cols-1 gap-4 xl:grid-cols-12"
      >
        <div className="xl:col-span-8">
          <SyncActivityChart
            points={trendPoints}
            range={dateRange}
            onRangeChange={setDateRange}
            isLoading={isLoading}
          />
        </div>
        <div className="xl:col-span-4">
          <ConnectionsOverview
            connections={connections}
            isLoading={isLoading}
          />
        </div>
      </section>

      <section
        aria-label="Recent sync jobs and platform activity"
        className="grid grid-cols-1 gap-4 xl:grid-cols-12"
      >
        <div className="min-w-0 xl:col-span-8">
          <RecentSyncJobs runs={recentRuns} isLoading={isLoading} />
        </div>
        <div className="xl:col-span-4">
          <ActivityFeed
            runs={recentRuns}
            schedulerHealth={schedulerHealth}
          />
        </div>
      </section>

      <section aria-label="Quick actions">
        <QuickActions />
      </section>
    </div>
  )
}
