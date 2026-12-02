import { useEffect, useRef } from 'react'
import { AlertCircle, Archive, Loader2, X } from 'lucide-react'
import type { PipelineRecord } from '../../types/pipeline.ts'
import { Button } from '../ui/Button.tsx'

export interface ArchivePipelineDialogProps {
  pipeline: PipelineRecord | null
  isArchiving?: boolean
  errorMessage?: string | null
  onCancel: () => void
  onConfirmArchive: (pipeline: PipelineRecord) => void
}

export function ArchivePipelineDialog({
  pipeline,
  isArchiving = false,
  errorMessage = null,
  onCancel,
  onConfirmArchive,
}: ArchivePipelineDialogProps) {
  const cancelButtonRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!pipeline) return
    cancelButtonRef.current?.focus()

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !isArchiving) {
        onCancel()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [pipeline, isArchiving, onCancel])

  if (!pipeline) return null

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="archive-pipeline-title"
      aria-describedby="archive-pipeline-description"
    >
      <div
        className="fixed inset-0 bg-zinc-950/40 transition-opacity dark:bg-zinc-950/70"
        onClick={() => {
          if (!isArchiving) onCancel()
        }}
      />

      <div
        onClick={(e) => e.stopPropagation()}
        className="relative z-10 w-full max-w-md overflow-hidden rounded-lg border border-zinc-200 bg-white shadow-xl dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-zinc-200/80 px-5 py-4 dark:border-zinc-800">
          <div className="flex items-start gap-3">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-amber-200/80 bg-amber-50 text-amber-600 dark:border-amber-900/70 dark:bg-amber-950/50 dark:text-amber-400">
              <Archive className="h-4 w-4" aria-hidden="true" />
            </span>
            <div>
              <h2
                id="archive-pipeline-title"
                className="text-base font-semibold tracking-tight text-zinc-950 dark:text-zinc-50"
              >
                Archive pipeline
              </h2>
              <p className="mt-0.5 text-xs text-zinc-500 dark:text-zinc-400">
                Permanently retire pipeline into read-only archived state
              </p>
            </div>
          </div>

          <button
            type="button"
            disabled={isArchiving}
            onClick={onCancel}
            aria-label="Cancel and close archive dialog"
            className="inline-flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-zinc-400 transition-colors hover:bg-zinc-100 hover:text-zinc-700 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div className="space-y-3.5 px-5 py-4">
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

          <p
            id="archive-pipeline-description"
            className="text-xs leading-relaxed text-zinc-600 dark:text-zinc-300"
          >
            Archiving{' '}
            <strong className="font-semibold text-zinc-900 dark:text-zinc-100">
              {pipeline.name}
            </strong>{' '}
            sets <span className="font-mono">status = archived</span> and{' '}
            <span className="font-mono">isEnabled = false</span>. Archived
            pipelines are immutable, cannot be edited or enabled, and remain
            preserved for audit and future run-history compatibility.
          </p>

          <div className="rounded-md border border-zinc-200/80 bg-zinc-50/70 px-3 py-2 text-xs dark:border-zinc-800 dark:bg-zinc-950/60">
            <div className="font-semibold text-zinc-900 dark:text-zinc-100">
              {pipeline.name} (v{pipeline.pipelineVersion})
            </div>
            <div className="mt-0.5 font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
              {pipeline.sourceObjectKey} → {pipeline.destinationObjectKey}
            </div>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-zinc-200/80 bg-zinc-50/60 px-5 py-3 dark:border-zinc-800 dark:bg-zinc-950/60">
          <Button
            ref={cancelButtonRef}
            variant="secondary"
            size="sm"
            disabled={isArchiving}
            onClick={onCancel}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            Cancel
          </Button>
          <Button
            variant="secondary"
            size="sm"
            disabled={isArchiving}
            onClick={() => onConfirmArchive(pipeline)}
            className="border-amber-300 bg-amber-600 text-white hover:border-amber-400 hover:bg-amber-700 hover:text-white dark:border-amber-700"
          >
            {isArchiving && (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            )}
            <span>{isArchiving ? 'Archiving…' : 'Archive Pipeline'}</span>
          </Button>
        </div>
      </div>
    </div>
  )
}
