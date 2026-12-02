import { useEffect, useRef, useState } from 'react'
import { AlertCircle, AlertTriangle, Loader2, RotateCcw, X } from 'lucide-react'
import type { PipelineRecord } from '../../types/pipeline.ts'
import { Button } from '../ui/Button.tsx'

export interface ResetCursorDialogProps {
  pipeline: PipelineRecord | null
  isResetting?: boolean
  errorMessage?: string | null
  onCancel: () => void
  onConfirmReset: (pipeline: PipelineRecord, reason?: string) => void
}

export function ResetCursorDialog({
  pipeline,
  isResetting = false,
  errorMessage = null,
  onCancel,
  onConfirmReset,
}: ResetCursorDialogProps) {
  const [reason, setReason] = useState('')
  const cancelButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!pipeline) return
    setReason('')
    cancelButtonRef.current?.focus()

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !isResetting) {
        onCancel()
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [pipeline, isResetting, onCancel])

  if (!pipeline) return null

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="reset-cursor-title"
      aria-describedby="reset-cursor-description"
    >
      <div
        className="fixed inset-0 bg-zinc-950/40 transition-opacity dark:bg-zinc-950/70"
        onClick={() => {
          if (!isResetting) onCancel()
        }}
      />

      <div
        onClick={(e) => e.stopPropagation()}
        className="relative z-10 w-full max-w-md overflow-hidden rounded-lg border border-zinc-200 bg-white shadow-xl dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-zinc-200/80 px-5 py-4 dark:border-zinc-800">
          <div className="flex items-start gap-3">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-amber-200/80 bg-amber-50 text-amber-600 dark:border-amber-900/70 dark:bg-amber-950/50 dark:text-amber-400">
              <RotateCcw className="h-4 w-4" aria-hidden="true" />
            </span>
            <div>
              <h2
                id="reset-cursor-title"
                className="text-base font-semibold tracking-tight text-zinc-950 dark:text-zinc-50"
              >
                Reset incremental cursor
              </h2>
              <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">
                Clears stored cursor watermark for &ldquo;{pipeline.name}&rdquo;
              </p>
            </div>
          </div>

          <button
            type="button"
            disabled={isResetting}
            onClick={onCancel}
            aria-label="Cancel and close cursor reset dialog"
            className="inline-flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-zinc-400 transition-colors hover:bg-zinc-100 hover:text-zinc-700 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div id="reset-cursor-description" className="space-y-3.5 px-5 py-4 text-xs">
          {errorMessage && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-md border border-rose-200/90 bg-rose-50/80 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
            >
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>{errorMessage}</span>
            </div>
          )}

          <div
            role="note"
            className="flex items-start gap-2 rounded-md border border-amber-200/90 bg-amber-50/70 px-3 py-2 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              The next incremental execution will behave as a{' '}
              <strong>first incremental run</strong>, extracting from{' '}
              <code className="font-mono">
                {pipeline.syncConfig.initialCursorValue !== null &&
                pipeline.syncConfig.initialCursorValue !== undefined
                  ? String(pipeline.syncConfig.initialCursorValue)
                  : 'all non-null source records'}
              </code>
              . Already-written destination rows are not deleted.
            </span>
          </div>

          <div>
            <label
              htmlFor="reset-cursor-reason"
              className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
            >
              Reason (optional, recorded in audit logs)
            </label>
            <input
              id="reset-cursor-reason"
              type="text"
              maxLength={200}
              disabled={isResetting}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="e.g., Re-backfill after cursor field change"
              className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-zinc-200/80 bg-zinc-50/60 px-5 py-3 dark:border-zinc-800 dark:bg-zinc-950/50">
          <Button
            ref={cancelButtonRef}
            variant="secondary"
            size="sm"
            disabled={isResetting}
            onClick={onCancel}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            Cancel
          </Button>
          <Button
            variant="secondary"
            size="sm"
            disabled={isResetting}
            onClick={() => onConfirmReset(pipeline, reason.trim() || undefined)}
            className="border-amber-300 bg-amber-600 text-white hover:border-amber-400 hover:bg-amber-700 hover:text-white dark:border-amber-700"
          >
            {isResetting ? (
              <>
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                <span>Resetting…</span>
              </>
            ) : (
              <>
                <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Confirm Reset Cursor</span>
              </>
            )}
          </Button>
        </div>
      </div>
    </div>
  )
}
