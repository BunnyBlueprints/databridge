import { useCallback, useEffect, useRef, useState } from 'react'
import { Activity, AlertCircle, Loader2, RefreshCw } from 'lucide-react'
import {
  getPipelineMetrics,
} from '../../services/monitoringService.ts'
import { RunApiClientError } from '../../services/runService.ts'
import type { PipelineMetricsResponse } from '../../types/monitoring.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers.ts'
import {
  formatRatePercent,
  formatRunDuration,
  formatThroughput,
} from '../pipelines/runHelpers.ts'

export interface PipelineMonitoringSummaryPanelProps {
  pipelineId: string
  refreshSignal?: number
}

export function PipelineMonitoringSummaryPanel({
  pipelineId,
  refreshSignal = 0,
}: PipelineMonitoringSummaryPanelProps) {
  const [windowHours, setWindowHours] = useState(168)
  const [metrics, setMetrics] = useState<PipelineMetricsResponse | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)

  const loadMetrics = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setIsLoading(true)
    try {
      const res = await getPipelineMetrics(pipelineId, windowHours, {
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      setMetrics(res)
      setError(null)
    } catch (err) {
      if (err instanceof RunApiClientError && err.isAborted) return
      setError(
        err instanceof Error
          ? err.message
          : 'Unable to load pipeline monitoring metrics.',
      )
    } finally {
      if (!controller.signal.aborted) {
        setIsLoading(false)
      }
    }
  }, [pipelineId, windowHours])

  useEffect(() => {
    void loadMetrics()
    return () => {
      abortRef.current?.abort()
    }
  }, [loadMetrics, refreshSignal])

  const sc = metrics?.statusCounts
  const activeCount = sc
    ? sc.pending + sc.running + sc.retrying + sc.recovering
    : 0

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 dark:border-zinc-800">
        <div className="flex items-center gap-2">
          <Activity className="h-4 w-4 text-emerald-600" aria-hidden="true" />
          <CardTitle className="dark:text-zinc-100">
            Pipeline Monitoring Metrics
          </CardTitle>
          {activeCount > 0 && (
            <Badge tone="emerald" dot>
              {activeCount} Active
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2">
          <label htmlFor="pipeline-metrics-window" className="sr-only">
            Metrics time window
          </label>
          <select
            id="pipeline-metrics-window"
            value={windowHours}
            onChange={(e) => setWindowHours(Number(e.target.value))}
            className="h-7 rounded-md border border-zinc-200 bg-white px-2 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value={24}>Last 24 hours</option>
            <option value={168}>Last 7 days</option>
            <option value={720}>Last 30 days</option>
          </select>
          <Button
            variant="secondary"
            size="sm"
            disabled={isLoading}
            onClick={() => void loadMetrics()}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh Metrics</span>
          </Button>
        </div>
      </CardHeader>
      <CardContent className="p-4">
        {error ? (
          <div
            role="alert"
            className="flex items-center gap-2 text-xs text-rose-700 dark:text-rose-300"
          >
            <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{error}</span>
          </div>
        ) : isLoading && !metrics ? (
          <div className="flex items-center justify-center gap-2 py-4 text-xs text-zinc-500">
            <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
            <span>Loading pipeline metrics…</span>
          </div>
        ) : metrics ? (
          <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-3 lg:grid-cols-6">
            <div>
              <div className="text-[11px] text-zinc-500">Total Runs</div>
              <div
                data-testid="pipeline-metric-total-runs"
                className="mt-0.5 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100"
              >
                {metrics.statusCounts.total}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                {metrics.statusCounts.completed} OK • {metrics.statusCounts.failed} Failed •{' '}
                {metrics.statusCounts.cancelled} Cancel
              </div>
            </div>
            <div>
              <div className="text-[11px] text-zinc-500">Success Rate</div>
              <div
                data-testid="pipeline-metric-success-rate"
                className="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-400"
              >
                {formatRatePercent(metrics.successRatePercent)}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Fail: {formatRatePercent(metrics.failureRatePercent)}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-zinc-500">Avg / P95 Duration</div>
              <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                {formatRunDuration(
                  metrics.avgDurationMs !== null ? Math.round(metrics.avgDurationMs) : null,
                )}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                P95:{' '}
                {formatRunDuration(
                  metrics.p95DurationMs !== null ? Math.round(metrics.p95DurationMs) : null,
                )}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-zinc-500">Rows Committed</div>
              <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                {metrics.totalRowsCommitted.toLocaleString()}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                {formatThroughput(metrics.rowsPerSecond, 'rows/s')}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-zinc-500">Retries / Recoveries</div>
              <div className="mt-0.5 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                {metrics.totalRetryAttempts} / {metrics.totalRecoveries}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Failed rows: {metrics.totalRowsFailed.toLocaleString()}
              </div>
            </div>
            <div>
              <div className="text-[11px] text-zinc-500">Last Success</div>
              <div className="mt-0.5 font-medium text-zinc-900 dark:text-zinc-100">
                {metrics.lastSuccessfulRunAt
                  ? formatPipelineTimestamp(metrics.lastSuccessfulRunAt)
                  : '—'}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                Last run:{' '}
                {metrics.lastRunAt ? formatPipelineTimestamp(metrics.lastRunAt) : '—'}
              </div>
            </div>
          </div>
        ) : null}
      </CardContent>
    </Card>
  )
}
