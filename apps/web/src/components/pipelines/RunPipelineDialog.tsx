import { useEffect, useRef } from 'react'
import { AlertCircle, AlertTriangle, Loader2, Play, X } from 'lucide-react'
import type {
  ConnectorCapability,
  PipelineRecord,
} from '../../types/pipeline.ts'
import { Button } from '../ui/Button.tsx'

export interface RunPipelineDialogProps {
  pipeline: PipelineRecord | null
  capabilities?: ConnectorCapability[]
  isTriggering?: boolean
  errorMessage?: string | null
  onCancel: () => void
  onConfirmRun: (pipeline: PipelineRecord) => void
}

export function RunPipelineDialog({
  pipeline,
  capabilities = [],
  isTriggering = false,
  errorMessage = null,
  onCancel,
  onConfirmRun,
}: RunPipelineDialogProps) {
  const cancelButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!pipeline) return
    cancelButtonRef.current?.focus()

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !isTriggering) {
        onCancel()
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [pipeline, isTriggering, onCancel])

  if (!pipeline) return null

  const capByType = new Map(capabilities.map((c) => [c.connectorType, c]))
  const dstCap = pipeline.destinationConnection
    ? capByType.get(pipeline.destinationConnection.connectorType)
    : undefined
  const nonTransactionalDest =
    dstCap !== undefined && !dstCap.supportsTransactionalWrites

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="run-pipeline-title"
      aria-describedby="run-pipeline-description"
    >
      <div
        className="fixed inset-0 bg-zinc-950/40 transition-opacity dark:bg-zinc-950/70"
        onClick={() => {
          if (!isTriggering) onCancel()
        }}
      />

      <div
        onClick={(e) => e.stopPropagation()}
        className="relative z-10 w-full max-w-lg overflow-hidden rounded-lg border border-zinc-200 bg-white shadow-xl dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-zinc-200/80 px-5 py-4 dark:border-zinc-800">
          <div className="flex items-start gap-3">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-emerald-200/80 bg-emerald-50 text-emerald-700 dark:border-emerald-900/70 dark:bg-emerald-950/50 dark:text-emerald-400">
              <Play className="h-4 w-4" aria-hidden="true" />
            </span>
            <div>
              <h2
                id="run-pipeline-title"
                className="text-base font-semibold tracking-tight text-zinc-950 dark:text-zinc-50"
              >
                Execute Manual Sync Run
              </h2>
              <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">
                Confirm source extraction, transforms, and destination writes
              </p>
            </div>
          </div>

          <button
            type="button"
            disabled={isTriggering}
            onClick={onCancel}
            aria-label="Cancel and close execution dialog"
            className="inline-flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-zinc-400 transition-colors hover:bg-zinc-100 hover:text-zinc-700 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div id="run-pipeline-description" className="space-y-3.5 px-5 py-4">
          {errorMessage && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-md border border-rose-200/90 bg-rose-50/80 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
            >
              <AlertCircle
                className="mt-0.5 h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400"
                aria-hidden="true"
              />
              <span>{errorMessage}</span>
            </div>
          )}

          <dl className="grid grid-cols-1 gap-2 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3 text-xs sm:grid-cols-2 dark:border-zinc-800 dark:bg-zinc-950/60">
            <div>
              <dt className="text-[11px] text-zinc-500">Pipeline</dt>
              <dd className="mt-0.5 font-medium text-zinc-900 dark:text-zinc-100">
                {pipeline.name}{' '}
                <span className="font-mono text-zinc-500">
                  (v{pipeline.pipelineVersion})
                </span>
              </dd>
            </div>
            <div>
              <dt className="text-[11px] text-zinc-500">Sync & Write Mode</dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                {pipeline.syncMode} •{' '}
                {pipeline.writeStrategy === 'upsert'
                  ? `upsert (${pipeline.writeConfig.conflictKeyFields.join(', ')})`
                  : `insert_only (${pipeline.writeConfig.conflictBehavior})`}
              </dd>
            </div>
            {pipeline.syncMode === 'incremental' && pipeline.syncConfig.cursorFieldPath && (
              <div className="sm:col-span-2 rounded border border-zinc-200/80 bg-white px-2.5 py-2 dark:border-zinc-800 dark:bg-zinc-900/70">
                <dt className="text-[11px] text-zinc-500">
                  Incremental Cursor Window
                </dt>
                <dd className="mt-1 space-y-1 text-zinc-800 dark:text-zinc-200">
                  <div className="font-mono">
                    {pipeline.syncConfig.cursorFieldPath} •{' '}
                    {pipeline.syncConfig.cursorStrategy ?? '—'}
                    {pipeline.syncConfig.cursorStrategy === 'timestamp' &&
                      ` • lookback ${pipeline.syncConfig.lookbackWindowSeconds}s`}
                  </div>
                  <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                    {pipeline.cursorState?.hasCursorState &&
                    pipeline.cursorState.lastCommittedCursor !== null ? (
                      <>
                        Subsequent Incremental Run — resuming from committed
                        cursor{' '}
                        <code className="font-mono text-zinc-800 dark:text-zinc-200">
                          {pipeline.cursorState.lastCommittedCursor}
                        </code>
                        {pipeline.syncConfig.cursorStrategy === 'timestamp'
                          ? ' (inclusive >= with lookback overlap; tied rows reprocessed idempotently).'
                          : ' (strict > committed ID).'}
                      </>
                    ) : pipeline.syncConfig.initialCursorValue !== null ? (
                      <>
                        First Incremental Run — starting from configured initial
                        cursor{' '}
                        <code className="font-mono text-zinc-800 dark:text-zinc-200">
                          {pipeline.syncConfig.initialCursorValue}
                        </code>
                        .
                      </>
                    ) : (
                      'First Incremental Run — no prior committed cursor; all non-null source cursor rows will be processed.'
                    )}
                  </div>
                </dd>
              </div>
            )}
            <div>
              <dt className="text-[11px] text-zinc-500">Source</dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                {pipeline.sourceConnection?.name ?? 'Source'} →{' '}
                {pipeline.sourceObjectKey}
              </dd>
            </div>
            <div>
              <dt className="text-[11px] text-zinc-500">Destination</dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                {pipeline.destinationConnection?.name ?? 'Destination'} →{' '}
                {pipeline.destinationObjectKey}
              </dd>
            </div>
            <div>
              <dt className="text-[11px] text-zinc-500">Mapping</dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                {pipeline.mapping?.name ?? pipeline.mappingId} (
                {pipeline.mapping?.ruleCount ?? 0} rules)
              </dd>
            </div>
            <div>
              <dt className="text-[11px] text-zinc-500">
                Batch Size / Commit Mode
              </dt>
              <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                {pipeline.syncConfig.batchSize} rows •{' '}
                {pipeline.writeConfig.commitPerBatch || nonTransactionalDest
                  ? 'commit per batch'
                  : 'single transaction'}
              </dd>
            </div>
          </dl>

          <div
            role="note"
            className="flex items-start gap-2 rounded-md border border-amber-200/90 bg-amber-50/70 px-3 py-2 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200"
          >
            <AlertTriangle
              className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400"
              aria-hidden="true"
            />
            <div className="space-y-1">
              <p className="font-medium">Real destination writes will execute.</p>
              <p className="text-amber-800/90 dark:text-amber-300/90">
                Records matching your field mapping will be written to{' '}
                <code className="font-mono">{pipeline.destinationObjectKey}</code>
                . Cross-system writes are non-atomic
                {nonTransactionalDest
                  ? ' (destination commits per batch and does not support multi-document transactions).'
                  : pipeline.writeConfig.commitPerBatch
                    ? ' (batches commit individually).'
                    : ' across source and destination.'}
              </p>
            </div>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-zinc-200/80 bg-zinc-50/60 px-5 py-3 dark:border-zinc-800 dark:bg-zinc-950/50">
          <Button
            ref={cancelButtonRef}
            variant="secondary"
            size="sm"
            disabled={isTriggering}
            onClick={onCancel}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            disabled={isTriggering}
            onClick={() => onConfirmRun(pipeline)}
          >
            {isTriggering ? (
              <>
                <Loader2
                  className="h-3.5 w-3.5 animate-spin"
                  aria-hidden="true"
                />
                <span>Starting Run…</span>
              </>
            ) : (
              <>
                <Play className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Start Manual Run</span>
              </>
            )}
          </Button>
        </div>
      </div>
    </div>
  )
}
