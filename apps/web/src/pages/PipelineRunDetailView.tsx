import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Clock,
  Layers,
  Loader2,
  Play,
  RefreshCw,
  ShieldCheck,
  Square,
} from 'lucide-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { PERMISSIONS } from '../types/auth.ts'
import { formatPipelineTimestamp } from '../components/pipelines/pipelineHelpers.ts'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  formatRetryCountdown,
  formatRunDuration,
  formatThroughput,
  getCheckpointStateDisplay,
  getRunStatusDisplay,
  isRunStatusActive,
} from '../components/pipelines/runHelpers.ts'
import { RunExecutionTimeline } from '../components/monitoring/RunExecutionTimeline.tsx'
import { RunLogsExplorer } from '../components/monitoring/RunLogsExplorer.tsx'
import { Badge } from '../components/ui/Badge.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../components/ui/Card.tsx'
import { getRunDetail } from '../services/monitoringService.ts'
import {
  cancelSyncRun,
  listRunCheckpoints,
  recoverSyncRun,
  RunApiClientError,
} from '../services/runService.ts'
import type { SyncRunDetailResponse } from '../types/monitoring.ts'
import type {
  SyncCheckpointRecord,
  SyncRunRecord,
  SyncRunReliabilityResponse,
} from '../types/run.ts'

function formatBoundarySummary(boundary: Record<string, unknown>): string {
  const parts: string[] = []
  if (typeof boundary.boundaryKind === 'string') {
    parts.push(boundary.boundaryKind)
  }
  if (
    typeof boundary.minCursorValue === 'string' ||
    typeof boundary.maxCursorValue === 'string'
  ) {
    parts.push(
      `cursor: ${String(boundary.minCursorValue ?? '—')} .. ${String(boundary.maxCursorValue ?? '—')}`,
    )
  }
  if (
    Array.isArray(boundary.keyFields) &&
    Array.isArray(boundary.lastKeyValues) &&
    boundary.keyFields.length === boundary.lastKeyValues.length
  ) {
    const pairs = boundary.keyFields.map(
      (k, idx) => `${String(k)}=${String(boundary.lastKeyValues && (boundary.lastKeyValues as unknown[])[idx])}`,
    )
    parts.push(`last: ${pairs.join(', ')}`)
  }
  return parts.length > 0 ? parts.join(' • ') : '—'
}

type RunDetailTab = 'overview' | 'metrics' | 'timeline' | 'logs' | 'checkpoints'

export function PipelineRunDetailView() {
  const { runId } = useParams<{ runId: string }>()
  const navigate = useNavigate()
  const { hasPermission } = useAuth()
  const canRecoverRuns = hasPermission(PERMISSIONS.RUNS_RECOVER)
  const canCancelRuns = hasPermission(PERMISSIONS.RUNS_CANCEL)

  const [run, setRun] = useState<SyncRunRecord | null>(null)
  const [detail, setDetail] = useState<SyncRunDetailResponse | null>(null)
  const [checkpoints, setCheckpoints] = useState<SyncCheckpointRecord[]>([])
  const [reliability, setReliability] =
    useState<SyncRunReliabilityResponse | null>(null)
  const [activeTab, setActiveTab] = useState<RunDetailTab>('overview')
  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [isCancelling, setIsCancelling] = useState(false)
  const [isRecovering, setIsRecovering] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const abortRef = useRef<AbortController | null>(null)
  const hasLoadedRef = useRef(false)
  const inFlightRef = useRef(false)
  const requestSeqRef = useRef(0)

  const loadRun = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (!runId) return
      if (opts?.silent && inFlightRef.current) return
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const seq = ++requestSeqRef.current
      inFlightRef.current = true

      if (!hasLoadedRef.current && !opts?.silent) {
        setIsLoading(true)
      } else {
        setIsRefreshing(true)
      }

      try {
        const [detailRes, cpRes] = await Promise.all([
          getRunDetail(runId, { signal: controller.signal }),
          listRunCheckpoints(runId, { limit: 200, offset: 0 }, { signal: controller.signal }),
        ])
        if (seq !== requestSeqRef.current || controller.signal.aborted) return
        hasLoadedRef.current = true
        setDetail(detailRes)
        setRun(detailRes.run)
        setCheckpoints(cpRes.items)
        setReliability(detailRes.reliability)
        setError(null)
      } catch (err) {
        if (seq !== requestSeqRef.current) return
        if (err instanceof RunApiClientError && err.isAborted) return
        setError(
          err instanceof Error
            ? err.message
            : 'Unable to load sync execution run.',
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
    [runId],
  )

  useEffect(() => {
    hasLoadedRef.current = false
    void loadRun()
    return () => {
      abortRef.current?.abort()
    }
  }, [loadRun])

  const active = run ? isRunStatusActive(run.status) : false
  const isRetrying = run?.status === 'retrying'

  useEffect(() => {
    if (!active) return
    const tick = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      void loadRun({ silent: true })
    }
    const timer = globalThis.setInterval(tick, ACTIVE_RUN_POLL_INTERVAL_MS)
    const onVis = () => {
      if (!document.hidden) {
        void loadRun({ silent: true })
      }
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      globalThis.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [active, loadRun])

  useEffect(() => {
    if (!isRetrying) return
    const tick = globalThis.setInterval(() => {
      setNowMs(Date.now())
    }, 500)
    return () => globalThis.clearInterval(tick)
  }, [isRetrying])

  const handleCancel = async () => {
    if (!run) return
    setIsCancelling(true)
    setActionError(null)
    try {
      const updated = await cancelSyncRun(run.id, {
        reason: 'Cancelled by operator from run detail view',
      })
      setRun(updated)
      await loadRun({ silent: true })
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Unable to cancel execution run.',
      )
    } finally {
      setIsCancelling(false)
    }
  }

  const handleRecover = async (action: 'resume' | 'abort') => {
    if (!run) return
    setIsRecovering(true)
    setActionError(null)
    try {
      await recoverSyncRun(run.id, {
        action,
        reason:
          action === 'resume'
            ? 'Safe resume triggered from run reliability UI'
            : 'Intervention aborted from run reliability UI',
        actor: 'operator_ui',
      })
      await loadRun({ silent: true })
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Unable to execute run recovery.',
      )
    } finally {
      setIsRecovering(false)
    }
  }

  if (isLoading) {
    return (
      <div className="flex flex-col items-center justify-center gap-3 rounded-lg border border-zinc-200 bg-white px-6 py-16 dark:border-zinc-800 dark:bg-zinc-900">
        <Loader2 className="h-6 w-6 animate-spin text-emerald-600" />
        <p className="text-xs text-zinc-500 dark:text-zinc-400">
          Loading execution run details…
        </p>
      </div>
    )
  }

  if (error || !run) {
    return (
      <div className="flex flex-col items-center justify-center gap-3 rounded-lg border border-zinc-200 bg-white px-6 py-14 text-center dark:border-zinc-800 dark:bg-zinc-900">
        <AlertCircle className="h-7 w-7 text-rose-500" aria-hidden="true" />
        <p className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
          Unable to load sync run
        </p>
        <p className="text-xs text-zinc-500 dark:text-zinc-400">
          {error ?? 'Sync run could not be found.'}
        </p>
        <Button
          variant="secondary"
          size="sm"
          onClick={() => navigate('/pipelines')}
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
          <span>Back to Pipelines</span>
        </Button>
      </div>
    )
  }

  const badge = getRunStatusDisplay(run.status)
  const snapshot = run.executionSnapshot
  const retryAttempt = reliability?.retryAttempt ?? run.retryAttempt ?? 0
  const maxRetries = reliability?.maxRetries ?? run.maxRetries ?? 0
  const recoveryCount = reliability?.recoveryCount ?? run.recoveryCount ?? 0

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <Link
              to={`/pipelines/${run.pipelineId}`}
              className="inline-flex items-center gap-1 text-xs font-medium text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{run.pipelineName ?? 'Pipeline'}</span>
            </Link>
            <span className="text-zinc-300 dark:text-zinc-700">/</span>
            <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-50">
              Sync Run {run.id.slice(0, 8)}
            </h1>
            <Badge tone={badge.tone} dot={badge.dot}>
              {badge.label}
            </Badge>
            <Badge tone="zinc">{run.syncMode}</Badge>
            <Badge tone={run.triggerType === 'scheduled' ? 'sky' : 'zinc'}>
              {run.triggerType === 'scheduled' ? 'Scheduled' : 'Manual'}
            </Badge>
            <Badge tone="zinc">v{run.pipelineVersion}</Badge>
            {retryAttempt > 0 && (
              <Badge tone="amber">
                Retry {retryAttempt}/{maxRetries}
              </Badge>
            )}
            {recoveryCount > 0 && (
              <Badge tone="zinc">Recovered ×{recoveryCount}</Badge>
            )}
          </div>
          <p className="flex flex-wrap items-center gap-2 text-xs text-zinc-500 dark:text-zinc-400">
            <Clock className="h-3.5 w-3.5" aria-hidden="true" />
            <span>
              Created {formatPipelineTimestamp(run.createdAt)} • Started{' '}
              {formatPipelineTimestamp(run.startedAt)} • Finished{' '}
              {formatPipelineTimestamp(run.finishedAt)} • Duration{' '}
              {formatRunDuration(run.durationMs)}
              {(run.initiatedByEmail || run.initiatedByType) &&
                ` • Initiated by ${run.initiatedByEmail ?? run.initiatedByType}`}
            </span>
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={isRefreshing || isRecovering}
            onClick={() => void loadRun({ silent: true })}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          {canRecoverRuns && reliability?.canResume && (
            <Button
              variant="primary"
              size="sm"
              disabled={isRecovering || isCancelling}
              onClick={() => void handleRecover('resume')}
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{isRecovering ? 'Resuming…' : 'Resume Safe Replay'}</span>
            </Button>
          )}
          {canRecoverRuns && reliability?.canAbort && !active && (
            <Button
              variant="secondary"
              size="sm"
              disabled={isRecovering}
              onClick={() => void handleRecover('abort')}
              className="text-rose-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-rose-400"
            >
              <Square className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Abort Intervention</span>
            </Button>
          )}
          {canCancelRuns && active && (
            <Button
              variant="secondary"
              size="sm"
              disabled={isCancelling || isRecovering}
              onClick={() => void handleCancel()}
              className="text-amber-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-amber-400"
            >
              <Square className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{isCancelling ? 'Stopping…' : 'Cancel Run'}</span>
            </Button>
          )}
        </div>
      </div>

      <div
        role="tablist"
        aria-label="Run observability sections"
        className="flex flex-wrap gap-1.5 border-b border-zinc-200 pb-2 dark:border-zinc-800"
      >
        {(
          [
            { id: 'overview', label: 'Overview' },
            { id: 'metrics', label: 'Metrics & Timing' },
            {
              id: 'timeline',
              label: `Timeline (${detail?.timeline.length ?? 0})`,
            },
            { id: 'logs', label: 'Structured Logs' },
            {
              id: 'checkpoints',
              label: `Checkpoints (${checkpoints.length})`,
            },
          ] as { id: RunDetailTab; label: string }[]
        ).map((tab) => {
          const selected = activeTab === tab.id
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={selected}
              onClick={() => setActiveTab(tab.id)}
              className={`rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
                selected
                  ? 'bg-emerald-600 text-white shadow-xs'
                  : 'text-zinc-600 hover:bg-zinc-100 dark:text-zinc-300 dark:hover:bg-zinc-800'
              }`}
            >
              {tab.label}
            </button>
          )
        })}
      </div>

      {actionError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{actionError}</span>
        </div>
      )}

      {run.status === 'retrying' && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200"
        >
          <RefreshCw className="mt-0.5 h-4 w-4 shrink-0 animate-spin" aria-hidden="true" />
          <div>
            <div className="font-semibold">
              Transient failure backoff — Attempt {retryAttempt} of {maxRetries}
            </div>
            <div className="mt-0.5">
              {formatRetryCountdown(reliability?.nextRetryAt ?? run.nextRetryAt, nowMs)}
              {run.lastRetryErrorCode ? ` (${run.lastRetryErrorCode})` : ''}
            </div>
          </div>
        </div>
      )}

      {(run.status === 'intervention_required' || run.interventionReason) && (
        <div
          role="alert"
          className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <div className="flex items-center gap-2 font-semibold">
            <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" aria-hidden="true" />
            <span>Operator Intervention Required</span>
          </div>
          <p className="mt-1">
            {run.interventionReason ??
              reliability?.blockingReason ??
              'An ambiguous destination write outcome or unsafe replay condition paused this run.'}
          </p>
        </div>
      )}

      {run.error && (
        <div
          role="alert"
          className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <div className="flex items-center gap-2 font-semibold">
            <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              Execution Error [{run.error.code}]
              {run.error.phase ? ` — Phase: ${run.error.phase}` : ''}
            </span>
          </div>
          <p className="mt-1 text-rose-800 dark:text-rose-200/90">
            {run.error.message}
          </p>
        </div>
      )}

      {activeTab === 'metrics' && detail && (
        <div className="space-y-4">
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardHeader className="px-4 py-3 dark:border-zinc-800">
                <CardTitle className="dark:text-zinc-100">
                  Phase Timing Breakdown
                </CardTitle>
              </CardHeader>
              <CardContent className="p-4 text-xs">
                <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                  <div>
                    <dt className="text-[11px] text-zinc-500">Queue Wait</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.queueWaitMs)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Total Duration</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.totalDurationMs)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Extract Phase</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.extractDurationMs)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Transform Phase</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.transformDurationMs)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Write Phase</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.writeDurationMs)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Retry Backoff / Recovery</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(detail.metrics.timing.retryBackoffDurationMs)} /{' '}
                      {formatRunDuration(detail.metrics.timing.recoveryDurationMs)}
                    </dd>
                  </div>
                </dl>
              </CardContent>
            </Card>

            <Card className="dark:border-zinc-800 dark:bg-zinc-900">
              <CardHeader className="px-4 py-3 dark:border-zinc-800">
                <CardTitle className="dark:text-zinc-100">
                  Throughput &amp; Batch Attempt Accounting
                </CardTitle>
              </CardHeader>
              <CardContent className="p-4 text-xs">
                <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                  <div>
                    <dt className="text-[11px] text-zinc-500">Rows / sec</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-emerald-700 dark:text-emerald-400">
                      {formatThroughput(detail.metrics.performance.rowsPerSecond, 'rows/s')}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Batches / sec</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatThroughput(detail.metrics.performance.batchesPerSecond, 'b/s')}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Avg Batch Time</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {formatRunDuration(
                        detail.metrics.performance.avgBatchDurationMs !== null
                          ? Math.round(detail.metrics.performance.avgBatchDurationMs)
                          : null,
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Rows Committed</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {detail.metrics.processing.rowsCommitted.toLocaleString()}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Attempted / Completed Batches</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {detail.metrics.processing.attemptedBatches} /{' '}
                      {detail.metrics.processing.batchesCompleted}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Retried / Replayed Batches</dt>
                    <dd className="mt-0.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                      {detail.metrics.processing.retriedBatches} /{' '}
                      {detail.metrics.processing.replayedBatches}
                    </dd>
                  </div>
                </dl>
              </CardContent>
            </Card>
          </div>
        </div>
      )}

      {activeTab === 'timeline' && (
        <RunExecutionTimeline events={detail?.timeline ?? []} />
      )}

      {activeTab === 'logs' && (
        <RunLogsExplorer runId={run.id} isActiveRun={active} />
      )}

      {(activeTab === 'overview' || activeTab === 'checkpoints') && (
        <>
          {activeTab === 'overview' && (
            <>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
        {[
          ['Extracted', run.counters.rowsExtracted],
          ['Transformed', run.counters.rowsTransformed],
          ['Inserted', run.counters.rowsInserted],
          ['Updated', run.counters.rowsUpdated],
          ['Skipped', run.counters.rowsSkipped],
          ['Failed', run.counters.rowsFailed],
          ['Batches', run.counters.batchesCompleted],
        ].map(([label, value]) => (
          <Card key={String(label)} className="dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="p-3">
              <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                {label}
              </div>
              <div
                className={`mt-1 font-mono text-lg font-semibold ${
                  label === 'Failed' && Number(value) > 0
                    ? 'text-rose-600 dark:text-rose-400'
                    : 'text-zinc-900 dark:text-zinc-100'
                }`}
              >
                {value}
              </div>
            </CardContent>
          </Card>
        ))}
      </div>

      {reliability && (
        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-emerald-600" aria-hidden="true" />
              <CardTitle className="dark:text-zinc-100">
                Reliability, Idempotency & Recovery Diagnostics
              </CardTitle>
            </div>
            <Badge tone={reliability.replaySafe ? 'emerald' : 'amber'}>
              {reliability.replaySafe ? 'Idempotent Replay Safe' : 'Non-Idempotent Write'}
            </Badge>
          </CardHeader>
          <CardContent className="space-y-3 p-4 text-xs">
            <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
              <div>
                <dt className="text-[11px] text-zinc-500">Idempotency Mode</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {reliability.idempotencyMode ?? '—'}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Retries</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {reliability.retryAttempt} / {reliability.maxRetries}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Recovery Count / Seq</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {reliability.recoveryCount} (from #
                  {reliability.resumedFromCheckpointSeq ?? 0})
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Active Lease</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {reliability.activeRecoveryLease ? 'Held by worker' : 'Released'}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Checkpoint Summary</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {reliability.checkpointCounts.committed} committed •{' '}
                  {reliability.checkpointCounts.ambiguous} ambiguous •{' '}
                  {reliability.checkpointCounts.failed} failed
                </dd>
              </div>
            </dl>
            {reliability.blockingReason && !reliability.canResume && run.status !== 'completed' && (
              <p className="rounded border border-zinc-200 bg-zinc-50 px-3 py-2 text-[11px] text-zinc-700 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-300">
                <strong>Recovery Gate:</strong> {reliability.blockingReason}
              </p>
            )}
          </CardContent>
        </Card>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="px-4 py-3 dark:border-zinc-800">
            <CardTitle className="dark:text-zinc-100">
              Execution Topology
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3 p-4 text-xs">
            <div className="flex flex-wrap items-center gap-2 font-mono text-zinc-800 dark:text-zinc-200">
              <span>
                {run.sourceConnectorType ?? 'Source'}: {run.sourceObjectKey}
              </span>
              <ArrowRight className="h-3.5 w-3.5 text-zinc-400" />
              <span>
                {run.destinationConnectorType ?? 'Destination'}:{' '}
                {run.destinationObjectKey}
              </span>
            </div>
            <dl className="grid grid-cols-2 gap-3 pt-1">
              <div>
                <dt className="text-[11px] text-zinc-500">Sync Mode</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {run.syncMode}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Write Strategy</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {run.writeStrategy}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Pipeline Version</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  v{run.pipelineVersion}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Mapping Version</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  v{run.mappingVersion}
                </dd>
              </div>
              {run.triggerType === 'scheduled' && (
                <>
                  <div>
                    <dt className="text-[11px] text-zinc-500">
                      Scheduled For
                    </dt>
                    <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                      {run.scheduledFor
                        ? formatPipelineTimestamp(run.scheduledFor)
                        : '—'}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">
                      Dispatch Delay
                    </dt>
                    <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                      {formatRunDuration(run.dispatchDelayMs)}
                    </dd>
                  </div>
                  {run.scheduledJobId && (
                    <div className="col-span-2">
                      <dt className="text-[11px] text-zinc-500">
                        Scheduled Occurrence Job ID
                      </dt>
                      <dd className="mt-0.5 font-mono text-zinc-700 dark:text-zinc-300">
                        {run.scheduledJobId}
                      </dd>
                    </div>
                  )}
                </>
              )}
            </dl>
          </CardContent>
        </Card>

        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="px-4 py-3 dark:border-zinc-800">
            <CardTitle className="dark:text-zinc-100">
              Immutable Execution Snapshot
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 text-xs">
            <dl className="grid grid-cols-2 gap-3">
              <div>
                <dt className="text-[11px] text-zinc-500">Batch Size</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {String(snapshot.batchSize ?? '—')}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Commit Per Batch</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {snapshot.commitPerBatch ? 'Yes' : 'No (single tx)'}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Conflict Behavior</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {String(snapshot.conflictBehavior ?? 'fail')}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Rules Applied</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {String(snapshot.ruleCount ?? '—')}
                </dd>
              </div>
              <div className="col-span-2">
                <dt className="text-[11px] text-zinc-500">
                  Destination Columns
                </dt>
                <dd className="mt-0.5 font-mono break-all text-zinc-800 dark:text-zinc-200">
                  {Array.isArray(snapshot.destinationColumns)
                    ? snapshot.destinationColumns.join(', ')
                    : '—'}
                </dd>
              </div>
            </dl>
          </CardContent>
        </Card>

        {run.syncMode === 'incremental' && (
          <Card className="lg:col-span-2 dark:border-zinc-800 dark:bg-zinc-900">
            <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
              <CardTitle className="dark:text-zinc-100">
                Incremental Cursor Progression
              </CardTitle>
              <Badge tone={run.cursorAdvanced ? 'emerald' : 'zinc'}>
                {run.cursorAdvanced ? 'Cursor Advanced' : 'Cursor Unchanged'}
              </Badge>
            </CardHeader>
            <CardContent className="p-4 text-xs">
              <dl className="grid grid-cols-1 gap-3 sm:grid-cols-3 lg:grid-cols-6">
                <div>
                  <dt className="text-[11px] text-zinc-500">Cursor Field</dt>
                  <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                    {run.cursorFieldPath ?? '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-zinc-500">Strategy</dt>
                  <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                    {run.cursorStrategy ?? '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-zinc-500">Cursor Before</dt>
                  <dd className="mt-0.5 font-mono break-all text-zinc-800 dark:text-zinc-200">
                    {run.cursorBefore ?? 'Initial / Unset'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-zinc-500">Cursor After</dt>
                  <dd className="mt-0.5 font-mono break-all text-zinc-800 dark:text-zinc-200">
                    {run.cursorAfter ?? 'Unchanged'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-zinc-500">
                    Lookback Window
                  </dt>
                  <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                    {snapshot.lookbackWindowSeconds !== undefined
                      ? `${String(snapshot.lookbackWindowSeconds)}s`
                      : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-zinc-500">Filter Bound</dt>
                  <dd className="mt-0.5 font-mono break-all text-zinc-800 dark:text-zinc-200">
                    {snapshot.cursorFilterOperator &&
                    snapshot.cursorFilterBound !== undefined
                      ? `${String(snapshot.cursorFilterOperator)} ${String(snapshot.cursorFilterBound)}`
                      : snapshot.cursorFilterOperator
                        ? String(snapshot.cursorFilterOperator)
                        : '—'}
                  </dd>
                </div>
              </dl>
            </CardContent>
          </Card>
        )}
      </div>
            </>
          )}

          <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="flex flex-row items-center justify-between px-4 py-3 dark:border-zinc-800">
            <div className="flex items-center gap-2">
              <Layers className="h-4 w-4 text-emerald-600" aria-hidden="true" />
              <CardTitle className="dark:text-zinc-100">
                Persisted Batch Checkpoints
              </CardTitle>
              <Badge tone="zinc">{checkpoints.length}</Badge>
            </div>
          </CardHeader>
          <CardContent className="p-0">
            {checkpoints.length === 0 ? (
              <div className="px-4 py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">
                No batch checkpoints recorded for this execution run.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-zinc-200 bg-zinc-50/70 text-[11px] text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
                      <th className="px-4 py-2 font-medium">Seq</th>
                      <th className="px-4 py-2 font-medium">State</th>
                      <th className="px-4 py-2 font-medium">Write Outcome</th>
                      <th className="px-4 py-2 font-medium">Rows (Ext / Ins / Upd / Skip)</th>
                      <th className="px-4 py-2 font-medium">Retries</th>
                      <th className="px-4 py-2 font-medium">Source Boundary</th>
                      <th className="px-4 py-2 font-medium">Committed</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-200/80 dark:divide-zinc-800">
                    {checkpoints.map((cp) => {
                      const cpBadge = getCheckpointStateDisplay(cp.checkpointState)
                      return (
                        <tr key={cp.id} className="align-top">
                          <td className="px-4 py-2.5 font-mono font-medium text-zinc-900 dark:text-zinc-100">
                            #{cp.sequenceNo}
                          </td>
                          <td className="px-4 py-2.5">
                            <Badge tone={cpBadge.tone}>{cpBadge.label}</Badge>
                            {cp.errorCode && (
                              <div className="mt-1 font-mono text-[10px] text-rose-600 dark:text-rose-400">
                                {cp.errorCode}
                              </div>
                            )}
                          </td>
                          <td className="px-4 py-2.5 font-mono text-zinc-700 dark:text-zinc-300">
                            {cp.writeOutcome}
                          </td>
                          <td className="px-4 py-2.5 font-mono text-zinc-700 dark:text-zinc-300">
                            {cp.rowsExtracted} / {cp.rowsInserted} / {cp.rowsUpdated} /{' '}
                            {cp.rowsSkipped}
                            {cp.rowsFailed > 0 && (
                              <span className="ml-1 text-rose-600 dark:text-rose-400">
                                ({cp.rowsFailed} failed)
                              </span>
                            )}
                          </td>
                          <td className="px-4 py-2.5 font-mono text-zinc-700 dark:text-zinc-300">
                            {cp.retryCount}
                          </td>
                          <td className="px-4 py-2.5 font-mono break-all text-zinc-600 dark:text-zinc-400">
                            {formatBoundarySummary(cp.sourceBoundary)}
                          </td>
                          <td className="px-4 py-2.5 text-zinc-500 dark:text-zinc-400">
                            {cp.committedAt ? formatPipelineTimestamp(cp.committedAt) : '—'}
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
        </>
      )}
    </div>
  )
}
