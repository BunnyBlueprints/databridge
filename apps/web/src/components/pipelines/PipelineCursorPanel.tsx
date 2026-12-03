import { AlertTriangle, Clock, Database, RotateCcw } from 'lucide-react'
import { Link } from 'react-router-dom'
import { PERMISSIONS } from '../../types/auth.ts'
import type { PipelineRecord } from '../../types/pipeline.ts'
import { useAuth } from '../auth/AuthContext.tsx'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from './pipelineHelpers.ts'

export interface PipelineCursorPanelProps {
  pipeline: PipelineRecord
  isBusy?: boolean
  onResetCursorRequest: () => void
}

export function PipelineCursorPanel({
  pipeline,
  isBusy = false,
  onResetCursorRequest,
}: PipelineCursorPanelProps) {
  const { hasPermission } = useAuth()
  const canResetCursor = hasPermission(PERMISSIONS.CURSORS_RESET)
  if (pipeline.syncMode !== 'incremental') return null

  const cs = pipeline.cursorState ?? null
  const hasCommittedCursor = Boolean(cs?.hasCursorState && cs.lastCommittedCursor !== null)
  const isArchived = pipeline.status === 'archived'
  const mismatchDetected = Boolean(
    cs && hasCommittedCursor && !cs.cursorConfigMatchesPipeline,
  )

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="flex flex-row items-center justify-between gap-2 px-4 py-3 dark:border-zinc-800">
        <div className="flex flex-wrap items-center gap-2">
          <Database className="h-4 w-4 text-emerald-600" aria-hidden="true" />
          <CardTitle className="dark:text-zinc-100">
            Incremental Cursor State
          </CardTitle>
          <Badge tone={hasCommittedCursor ? 'emerald' : 'zinc'}>
            {hasCommittedCursor ? 'Subsequent Runs Ready' : 'First Incremental Run'}
          </Badge>
          {mismatchDetected && (
            <Badge tone="amber">Config Mismatch — Reset Required</Badge>
          )}
        </div>

        {canResetCursor && (
          <Button
            variant="secondary"
            size="sm"
            disabled={isArchived || isBusy}
            onClick={onResetCursorRequest}
            title={
              isArchived
                ? 'Archived pipelines are immutable'
                : 'Deliberately reset incremental cursor state'
            }
            className="text-amber-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-amber-400"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Reset Cursor…</span>
          </Button>
        )}
      </CardHeader>

      <CardContent className="space-y-3 p-4 text-xs">
        {mismatchDetected && (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              Pipeline stream, cursor, or write settings changed since the stored cursor was
              committed. Reset the cursor state explicitly before triggering the next
              incremental run (or revert the edit).
            </span>
          </div>
        )}

        <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-[11px] text-zinc-500">Cursor Field & Strategy</dt>
            <dd className="mt-0.5 font-mono text-zinc-900 dark:text-zinc-100">
              {pipeline.syncConfig.cursorFieldPath ?? '—'} (
              {pipeline.syncConfig.cursorStrategy ?? '—'})
            </dd>
          </div>
          <div>
            <dt className="text-[11px] text-zinc-500">Last Committed Cursor</dt>
            <dd
              data-testid="committed-cursor-value"
              className="mt-0.5 font-mono break-all text-zinc-900 dark:text-zinc-100"
            >
              {hasCommittedCursor
                ? cs?.lastCommittedCursor
                : 'Not yet committed (first run)'}
            </dd>
          </div>
          <div>
            <dt className="text-[11px] text-zinc-500">
              Initial Cursor / Lookback
            </dt>
            <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
              {pipeline.syncConfig.initialCursorValue !== null &&
              pipeline.syncConfig.initialCursorValue !== undefined
                ? String(pipeline.syncConfig.initialCursorValue)
                : 'None (all non-null)'}{' '}
              • {pipeline.syncConfig.lookbackWindowSeconds}s overlap
            </dd>
          </div>
          <div>
            <dt className="text-[11px] text-zinc-500">
              Last Advanced / Resets
            </dt>
            <dd className="mt-0.5 flex flex-wrap items-center gap-1.5 text-zinc-800 dark:text-zinc-200">
              <Clock className="h-3 w-3 text-zinc-400" aria-hidden="true" />
              <span>{formatPipelineTimestamp(cs?.lastCommittedAt)}</span>
              {cs?.lastRunId && (
                <Link
                  to={`/runs/${cs.lastRunId}`}
                  className="font-mono text-emerald-700 underline underline-offset-2 dark:text-emerald-400"
                >
                  ({cs.lastRunId.slice(0, 8)})
                </Link>
              )}
              <span className="text-zinc-400">•</span>
              <span className="font-mono">{cs?.resetCount ?? 0} reset(s)</span>
            </dd>
          </div>
        </dl>

        <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
          {pipeline.syncConfig.cursorStrategy === 'timestamp'
            ? 'Timestamp incremental sync queries source rows with inclusive ">=" (and optional lookback subtraction) so records sharing identical timestamps are never skipped. Destination writes rely on idempotent conflict handling and cursor advances only after full run success.'
            : 'Monotonic ID incremental sync filters strictly ">" on committed cursor after the first run, ordering deterministically and advancing cursor only after run completion succeeds.'}
        </p>
      </CardContent>
    </Card>
  )
}
