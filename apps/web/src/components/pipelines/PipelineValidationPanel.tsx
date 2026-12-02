import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Clock,
  RefreshCw,
} from 'lucide-react'
import { Link } from 'react-router-dom'
import type {
  PipelineDriftStatus,
  PipelineStatus,
  PipelineValidationSummary,
} from '../../types/pipeline.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { formatPipelineTimestamp } from './pipelineHelpers.ts'

interface PipelineValidationPanelProps {
  status: PipelineStatus
  isEnabled: boolean
  validationSummary: PipelineValidationSummary | null
  driftStatus?: PipelineDriftStatus | null
  mappingId?: string
  sourceConnectionId?: string
  destinationConnectionId?: string
  isValidating?: boolean
  onValidate?: () => void
}

export function PipelineValidationPanel({
  status,
  isEnabled,
  validationSummary,
  driftStatus,
  mappingId,
  sourceConnectionId,
  destinationConnectionId,
  isValidating = false,
  onValidate,
}: PipelineValidationPanelProps) {
  const showDriftBanner = Boolean(
    driftStatus &&
      (driftStatus.hasSchemaDrift ||
        driftStatus.mappingVersionChanged ||
        driftStatus.requiresRevalidation),
  )

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader className="px-4 py-3 dark:border-zinc-800">
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="dark:text-zinc-100">
            Authoritative Backend Validation
          </CardTitle>
          {validationSummary ? (
            validationSummary.isValid ? (
              <Badge tone="emerald">
                <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                <span>
                  Valid
                  {validationSummary.warningCount > 0
                    ? ` (${validationSummary.warningCount} warning${
                        validationSummary.warningCount === 1 ? '' : 's'
                      })`
                    : ''}
                </span>
              </Badge>
            ) : (
              <Badge tone="rose">
                <AlertCircle className="h-3 w-3" aria-hidden="true" />
                <span>
                  {validationSummary.errorCount} error
                  {validationSummary.errorCount === 1 ? '' : 's'}
                  {validationSummary.warningCount > 0
                    ? `, ${validationSummary.warningCount} warning${
                        validationSummary.warningCount === 1 ? '' : 's'
                      }`
                    : ''}
                </span>
              </Badge>
            )
          ) : (
            <Badge tone="slate">
              <Clock className="h-3 w-3" aria-hidden="true" />
              <span>Not yet validated</span>
            </Badge>
          )}
          {!isEnabled && status !== 'archived' && (
            <Badge tone="amber">Disabled (cannot execute)</Badge>
          )}
        </div>

        <div className="flex items-center gap-2">
          {validationSummary?.validatedAt && (
            <span className="text-[11px] text-zinc-500 dark:text-zinc-400">
              Validated {formatPipelineTimestamp(validationSummary.validatedAt)}
            </span>
          )}
          {onValidate && status !== 'archived' && (
            <Button
              variant="secondary"
              size="sm"
              disabled={isValidating}
              onClick={onValidate}
              className="dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-100"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${isValidating ? 'animate-spin' : ''}`}
                aria-hidden="true"
              />
              <span>{isValidating ? 'Validating…' : 'Validate Now'}</span>
            </Button>
          )}
        </div>
      </CardHeader>

      <CardContent className="space-y-3 p-4">
        {showDriftBanner && driftStatus && status !== 'archived' && (
          <div
            role="status"
            className="flex flex-col gap-2 rounded-md border border-amber-200/90 bg-amber-50/70 p-3 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200"
          >
            <div className="flex items-start gap-2">
              <AlertTriangle
                className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400"
                aria-hidden="true"
              />
              <div className="space-y-1">
                <p className="font-semibold">
                  {driftStatus.hasSchemaDrift
                    ? 'Schema drift or unvalidated changes detected'
                    : driftStatus.mappingVersionChanged
                      ? 'Attached mapping version updated since last validation'
                      : 'Pipeline requires backend validation'}
                </p>
                <p className="text-[11px] opacity-90">
                  Run backend validation to evaluate readiness against current schemas and
                  mapping state.
                </p>
              </div>
            </div>
            <div className="flex flex-wrap gap-3 pl-6 text-[11px] font-medium">
              {mappingId && (
                <Link
                  to={`/mapping-studio?mappingId=${encodeURIComponent(mappingId)}`}
                  className="text-emerald-700 underline underline-offset-2 hover:text-emerald-800 dark:text-emerald-400"
                >
                  Open in Mapping Studio →
                </Link>
              )}
              {sourceConnectionId && (
                <Link
                  to={`/data-explorer?connectionId=${encodeURIComponent(sourceConnectionId)}`}
                  className="text-zinc-700 underline underline-offset-2 hover:text-zinc-900 dark:text-zinc-300"
                >
                  Inspect Source Schema →
                </Link>
              )}
              {destinationConnectionId && (
                <Link
                  to={`/data-explorer?connectionId=${encodeURIComponent(destinationConnectionId)}`}
                  className="text-zinc-700 underline underline-offset-2 hover:text-zinc-900 dark:text-zinc-300"
                >
                  Inspect Destination Schema →
                </Link>
              )}
            </div>
          </div>
        )}

        {!validationSummary && (
          <p className="text-xs text-zinc-500 dark:text-zinc-400">
            This pipeline is saved in <strong className="font-medium">draft</strong>{' '}
            state. Run backend validation to verify connections, schemas, mapping
            validity, incremental cursors, and write strategy keys.
          </p>
        )}

        {validationSummary && validationSummary.issues.length === 0 && (
          <div className="flex items-center gap-2 rounded-md border border-emerald-200/80 bg-emerald-50/60 px-3 py-2.5 text-xs text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200">
            <CheckCircle2
              className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400"
              aria-hidden="true"
            />
            <span>
              All backend pipeline configuration checks passed against current schemas,
              mapping rules, connector capabilities, and write constraints.
            </span>
          </div>
        )}

        {validationSummary && validationSummary.issues.length > 0 && (
          <ul className="space-y-2" aria-label="Pipeline validation issues">
            {validationSummary.issues.map((issue, idx) => {
              const isError = issue.severity === 'error'
              return (
                <li
                  key={`${issue.code}-${issue.fieldPath ?? 'global'}-${idx}`}
                  className={`flex items-start gap-2.5 rounded-md border px-3 py-2 text-xs ${
                    isError
                      ? 'border-rose-200/90 bg-rose-50/70 text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200'
                      : 'border-amber-200/90 bg-amber-50/70 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200'
                  }`}
                >
                  {isError ? (
                    <AlertCircle
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600 dark:text-rose-400"
                      aria-hidden="true"
                    />
                  ) : (
                    <AlertTriangle
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400"
                      aria-hidden="true"
                    />
                  )}
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-mono text-[11px] font-semibold">
                        {issue.code}
                      </span>
                      {issue.fieldPath && (
                        <span className="rounded bg-white/80 px-1.5 py-0.5 font-mono text-[10px] text-zinc-700 dark:bg-zinc-900/80 dark:text-zinc-300">
                          {issue.fieldPath}
                        </span>
                      )}
                    </div>
                    <p className="leading-relaxed">{issue.message}</p>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}
