import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  ArrowRight,
  Clock,
  Loader2,
  RefreshCw,
  Square,
} from 'lucide-react'
import { Link } from 'react-router-dom'
import {
  cancelSyncRun,
  listPipelineRuns,
  RunApiClientError,
} from '../../services/runService.ts'
import type { SyncRunRecord } from '../../types/run.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from './pipelineHelpers.ts'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  formatRunDuration,
  getRunStatusDisplay,
  isRunStatusActive,
} from './runHelpers.ts'

export interface PipelineRunHistoryPanelProps {
  pipelineId: string
  refreshSignal?: number
  onActiveRunSettled?: () => void
}

export function PipelineRunHistoryPanel({
  pipelineId,
  refreshSignal = 0,
  onActiveRunSettled,
}: PipelineRunHistoryPanelProps) {
  const [runs, setRuns] = useState<SyncRunRecord[]>([])
  const [total, setTotal] = useState(0)
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [cancellingRunId, setCancellingRunId] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const hasLoadedOnceRef = useRef(false)
  const hadActiveRunRef = useRef(false)
  const inFlightRef = useRef(false)
  const requestSeqRef = useRef(0)
  const onActiveRunSettledRef = useRef(onActiveRunSettled)
  onActiveRunSettledRef.current = onActiveRunSettled

  const loadRuns = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (opts?.silent && inFlightRef.current) return
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const seq = ++requestSeqRef.current
      inFlightRef.current = true

      if (!hasLoadedOnceRef.current && !opts?.silent) {
        setIsLoading(true)
      } else {
        setIsRefreshing(true)
      }

      try {
        const res = await listPipelineRuns(
          pipelineId,
          { limit: 20, offset: 0 },
          { signal: controller.signal },
        )
        if (seq !== requestSeqRef.current || controller.signal.aborted) return
        hasLoadedOnceRef.current = true
        setRuns(res.items)
        setTotal(res.total)
        setError(null)
        const nowHasActive = res.items.some((r) => isRunStatusActive(r.status))
        if (hadActiveRunRef.current && !nowHasActive) {
          onActiveRunSettledRef.current?.()
        }
        hadActiveRunRef.current = nowHasActive
      } catch (err) {
        if (seq !== requestSeqRef.current) return
        if (err instanceof RunApiClientError && err.isAborted) return
        setError(
          err instanceof Error
            ? err.message
            : 'Unable to load execution run history.',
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
    [pipelineId],
  )

  useEffect(() => {
    hasLoadedOnceRef.current = false
    void loadRuns()
    return () => {
      abortRef.current?.abort()
    }
  }, [loadRuns, refreshSignal])

  const hasActiveRun = runs.some((r) => isRunStatusActive(r.status))

  useEffect(() => {
    const intervalMs = hasActiveRun ? ACTIVE_RUN_POLL_INTERVAL_MS : 5000
    const tick = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      void loadRuns({ silent: true })
    }
    const timer = globalThis.setInterval(tick, intervalMs)
    const onVis = () => {
      if (!document.hidden) {
        void loadRuns({ silent: true })
      }
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      globalThis.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [hasActiveRun, loadRuns])

  const handleCancelRun = async (runId: string) => {
    setCancellingRunId(runId)
    try {
      await cancelSyncRun(runId, { reason: 'Cancelled from pipeline detail' })
      await loadRuns({ silent: true })
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : 'Unable to request run cancellation.',
      )
    } finally {
      setCancellingRunId(null)
    }
  }

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between gap-2 px-4 py-3 dark:border-zinc-800">
        <div className="flex items-center gap-2">
          <CardTitle className="dark:text-zinc-100">Execution Runs</CardTitle>
          <Badge tone="zinc">{total}</Badge>
          {hasActiveRun && (
            <Badge tone="emerald" dot>
              Live polling
            </Badge>
          )}
        </div>
        <Button
          variant="secondary"
          size="sm"
          disabled={isLoading || isRefreshing}
          onClick={() => void loadRuns({ silent: true })}
          className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
            aria-hidden="true"
          />
          <span>Refresh Runs</span>
        </Button>
      </CardHeader>
      <CardContent className="p-0">
        {error && (
          <div
            role="alert"
            className="m-4 flex items-start gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
          >
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{error}</span>
          </div>
        )}

        {isLoading ? (
          <div className="flex items-center justify-center gap-2 py-8 text-xs text-zinc-500">
            <Loader2 className="h-4 w-4 animate-spin text-emerald-600" />
            <span>Loading execution runs…</span>
          </div>
        ) : runs.length === 0 ? (
          <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">
            No execution runs recorded yet. Use <strong>Run Pipeline</strong>{' '}
            above to start a manual sync run.
          </div>
        ) : (
          <div className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
            {runs.map((run) => {
              const badge = getRunStatusDisplay(run.status)
              const active = isRunStatusActive(run.status)
              return (
                <div
                  key={run.id}
                  className="flex flex-col gap-2.5 px-4 py-3 lg:flex-row lg:items-center lg:justify-between"
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone={badge.tone} dot={badge.dot}>
                        {badge.label}
                      </Badge>
                      <span className="font-mono text-xs text-zinc-700 dark:text-zinc-200">
                        {run.id.slice(0, 8)}
                      </span>
                      <Badge tone="zinc">{run.syncMode}</Badge>
                      <Badge
                        tone={run.triggerType === 'scheduled' ? 'sky' : 'zinc'}
                      >
                        {run.triggerType === 'scheduled'
                          ? 'Scheduled'
                          : 'Manual'}
                      </Badge>
                      <Badge tone="zinc">v{run.pipelineVersion}</Badge>
                      {(run.retryAttempt ?? 0) > 0 && (
                        <Badge tone="amber">
                          Retry {run.retryAttempt}/{run.maxRetries ?? run.retryAttempt}
                        </Badge>
                      )}
                      {(run.recoveryCount ?? 0) > 0 && (
                        <Badge tone="zinc">
                          Recovered ×{run.recoveryCount}
                        </Badge>
                      )}
                      <span className="inline-flex items-center gap-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                        <Clock className="h-3 w-3" aria-hidden="true" />
                        {formatPipelineTimestamp(run.startedAt ?? run.createdAt)}{' '}
                        • {formatRunDuration(run.durationMs)}
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-zinc-600 dark:text-zinc-300">
                      <span>
                        Extracted:{' '}
                        <strong className="font-mono">
                          {run.counters.rowsExtracted}
                        </strong>
                      </span>
                      <span>
                        Transformed:{' '}
                        <strong className="font-mono">
                          {run.counters.rowsTransformed}
                        </strong>
                      </span>
                      <span>
                        Inserted:{' '}
                        <strong className="font-mono">
                          {run.counters.rowsInserted}
                        </strong>
                      </span>
                      <span>
                        Updated:{' '}
                        <strong className="font-mono">
                          {run.counters.rowsUpdated}
                        </strong>
                      </span>
                      <span>
                        Skipped:{' '}
                        <strong className="font-mono">
                          {run.counters.rowsSkipped}
                        </strong>
                      </span>
                      <span>
                        Failed:{' '}
                        <strong
                          className={`font-mono ${run.counters.rowsFailed > 0 ? 'text-rose-600 dark:text-rose-400' : ''}`}
                        >
                          {run.counters.rowsFailed}
                        </strong>
                      </span>
                      <span>
                        Batches:{' '}
                        <strong className="font-mono">
                          {run.counters.batchesCompleted}
                        </strong>
                      </span>
                    </div>

                    {run.syncMode === 'incremental' && (
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-zinc-500 dark:text-zinc-400">
                        <span>
                          Cursor ({run.cursorFieldPath ?? '—'}):
                        </span>
                        <code className="font-mono text-zinc-700 dark:text-zinc-200">
                          {run.cursorBefore ?? 'initial'} →{' '}
                          {run.cursorAfter ?? 'unchanged'}
                        </code>
                        <Badge tone={run.cursorAdvanced ? 'emerald' : 'zinc'}>
                          {run.cursorAdvanced ? 'advanced' : 'unchanged'}
                        </Badge>
                      </div>
                    )}

                    {run.interventionReason && (
                      <div className="rounded border border-amber-300 bg-amber-50/80 px-2.5 py-1.5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-200">
                        {run.interventionReason}
                      </div>
                    )}

                    {run.error && (
                      <div className="rounded border border-rose-200/80 bg-rose-50/80 px-2.5 py-1.5 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200">
                        <span className="font-mono font-medium">
                          [{run.error.code}]
                        </span>{' '}
                        {run.error.phase && (
                          <span className="font-mono">({run.error.phase}) </span>
                        )}
                        {run.error.message}
                      </div>
                    )}
                  </div>

                  <div className="flex shrink-0 items-center gap-2">
                    {active && (
                      <Button
                        variant="secondary"
                        size="sm"
                        disabled={cancellingRunId === run.id}
                        onClick={() => void handleCancelRun(run.id)}
                        className="text-amber-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-amber-400"
                      >
                        <Square className="h-3 w-3" aria-hidden="true" />
                        <span>
                          {cancellingRunId === run.id ? 'Stopping…' : 'Cancel'}
                        </span>
                      </Button>
                    )}
                    <Link
                      to={`/runs/${run.id}`}
                      className="inline-flex h-8 items-center gap-1 rounded-md border border-zinc-200 bg-white px-2.5 text-xs font-medium text-zinc-700 hover:bg-zinc-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
                    >
                      <span>Run Details</span>
                      <ArrowRight className="h-3 w-3" aria-hidden="true" />
                    </Link>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
