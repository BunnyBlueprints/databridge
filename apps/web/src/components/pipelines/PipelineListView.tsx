import {
  AlertCircle,
  AlertTriangle,
  Archive,
  ArrowRight,
  CheckCircle2,
  Eye,
  Pencil,
  Play,
  Plus,
  Power,
  RefreshCw,
  Search,
  ShieldCheck,
  Workflow,
  X,
} from 'lucide-react'
import type { Connection } from '../../types/connection.ts'
import { PERMISSIONS } from '../../types/auth.ts'
import type {
  ConnectorCapability,
  PipelineRecord,
  PipelineStatus,
} from '../../types/pipeline.ts'
import { useAuth } from '../auth/AuthContext.tsx'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader } from '../ui/Card.tsx'
import { ConnectorIcon } from '../ui/ConnectorIcon.tsx'
import {
  formatPipelineTimestamp,
  getPipelineStatusDisplay,
} from './pipelineHelpers.ts'
import { evaluatePipelineRunEligibility } from './runHelpers.ts'

export type PipelineStatusFilter = 'All' | PipelineStatus
export type PipelineEnabledFilter = 'All' | 'enabled' | 'disabled'

interface PipelineListViewProps {
  pipelines: PipelineRecord[]
  total: number
  limit: number
  offset: number
  connections: Connection[]
  capabilities?: ConnectorCapability[]
  searchQuery: string
  statusFilter: PipelineStatusFilter
  enabledFilter: PipelineEnabledFilter
  includeArchived: boolean
  sourceConnectionFilter: string
  destinationConnectionFilter: string
  isLoading: boolean
  isRefreshing: boolean
  busyPipelineId: string | null
  error: string | null
  actionFeedback: { tone: 'emerald' | 'rose' | 'amber'; message: string } | null
  onDismissFeedback: () => void
  onSearchChange: (value: string) => void
  onStatusFilterChange: (status: PipelineStatusFilter) => void
  onEnabledFilterChange: (enabled: PipelineEnabledFilter) => void
  onIncludeArchivedChange: (include: boolean) => void
  onSourceConnectionFilterChange: (connectionId: string) => void
  onDestinationConnectionFilterChange: (connectionId: string) => void
  onClearFilters: () => void
  onPageChange: (nextOffset: number) => void
  onRefresh: () => void
  onCreateNew: () => void
  onViewPipeline: (pipeline: PipelineRecord) => void
  onEditPipeline: (pipeline: PipelineRecord) => void
  onValidatePipeline: (pipeline: PipelineRecord) => void
  onToggleEnabled: (pipeline: PipelineRecord) => void
  onRunPipeline: (pipeline: PipelineRecord) => void
  onArchiveRequest: (pipeline: PipelineRecord) => void
}

const STATUS_OPTIONS: Array<{ value: PipelineStatusFilter; label: string }> = [
  { value: 'All', label: 'All active statuses' },
  { value: 'draft', label: 'Draft' },
  { value: 'ready', label: 'Ready' },
  { value: 'invalid', label: 'Invalid' },
  { value: 'disabled', label: 'Disabled' },
  { value: 'archived', label: 'Archived' },
]

export function PipelineListView({
  pipelines,
  total,
  limit,
  offset,
  connections,
  capabilities = [],
  searchQuery,
  statusFilter,
  enabledFilter,
  includeArchived,
  sourceConnectionFilter,
  destinationConnectionFilter,
  isLoading,
  isRefreshing,
  busyPipelineId,
  error,
  actionFeedback,
  onDismissFeedback,
  onSearchChange,
  onStatusFilterChange,
  onEnabledFilterChange,
  onIncludeArchivedChange,
  onSourceConnectionFilterChange,
  onDestinationConnectionFilterChange,
  onClearFilters,
  onPageChange,
  onRefresh,
  onCreateNew,
  onViewPipeline,
  onEditPipeline,
  onValidatePipeline,
  onToggleEnabled,
  onRunPipeline,
  onArchiveRequest,
}: PipelineListViewProps) {
  const { hasPermission } = useAuth()
  const canWritePipelines = hasPermission(PERMISSIONS.PIPELINES_WRITE)
  const canRunPipelines = hasPermission(PERMISSIONS.RUNS_EXECUTE)
  const connectionById = new Map(connections.map((c) => [c.id, c]))
  const capByType = new Map(capabilities.map((c) => [c.connectorType, c]))
  const hasFilters =
    searchQuery.trim() !== '' ||
    statusFilter !== 'All' ||
    enabledFilter !== 'All' ||
    includeArchived ||
    sourceConnectionFilter !== '' ||
    destinationConnectionFilter !== ''

  const rangeStart = total === 0 ? 0 : offset + 1
  const rangeEnd = Math.min(offset + pipelines.length, total)
  const canPrev = offset > 0
  const canNext = offset + limit < total

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-50">
            Pipelines
          </h1>
          <p className="mt-1 text-sm text-zinc-500 dark:text-zinc-400">
            Define, validate, and manually execute full-load
            source-to-destination synchronization pipelines.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={onRefresh}
            disabled={isLoading || isRefreshing}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          {canWritePipelines && (
            <Button variant="primary" size="sm" onClick={onCreateNew}>
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              <span>New Pipeline</span>
            </Button>
          )}
        </div>
      </div>

      {actionFeedback && (
        <div
          role={actionFeedback.tone === 'rose' ? 'alert' : 'status'}
          className={`flex items-start justify-between gap-3 rounded-lg border px-4 py-3 text-xs ${
            actionFeedback.tone === 'emerald'
              ? 'border-emerald-200 bg-emerald-50 text-emerald-900 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200'
              : actionFeedback.tone === 'amber'
                ? 'border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200'
                : 'border-rose-200 bg-rose-50 text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200'
          }`}
        >
          <div className="flex items-start gap-2">
            {actionFeedback.tone === 'emerald' ? (
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            ) : actionFeedback.tone === 'amber' ? (
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            ) : (
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            )}
            <span>{actionFeedback.message}</span>
          </div>
          <button
            type="button"
            onClick={onDismissFeedback}
            aria-label="Dismiss notification"
            className="rounded p-0.5 opacity-70 hover:opacity-100"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader className="px-4 py-3 dark:border-zinc-800">
          <div className="w-full space-y-2.5">
            <div className="grid w-full grid-cols-1 gap-2.5 md:grid-cols-2 lg:grid-cols-5">
              <div className="relative lg:col-span-2">
                <Search
                  className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400"
                  aria-hidden="true"
                />
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(e) => onSearchChange(e.target.value)}
                  placeholder="Search pipelines or objects…"
                  aria-label="Search pipelines"
                  className="h-8 w-full rounded-md border border-zinc-200 bg-white pr-7 pl-8 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
                {searchQuery && (
                  <button
                    type="button"
                    onClick={() => onSearchChange('')}
                    aria-label="Clear search query"
                    className="absolute top-1/2 right-2 -translate-y-1/2 text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200"
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                )}
              </div>

              <select
                value={statusFilter}
                onChange={(e) =>
                  onStatusFilterChange(e.target.value as PipelineStatusFilter)
                }
                aria-label="Filter by status"
                className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              >
                {STATUS_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>

              <select
                value={enabledFilter}
                onChange={(e) =>
                  onEnabledFilterChange(e.target.value as PipelineEnabledFilter)
                }
                aria-label="Filter by enabled state"
                className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              >
                <option value="All">All states (Enabled & Disabled)</option>
                <option value="enabled">Enabled only</option>
                <option value="disabled">Disabled only</option>
              </select>

              <select
                value={sourceConnectionFilter}
                onChange={(e) => onSourceConnectionFilterChange(e.target.value)}
                aria-label="Filter by source connection"
                className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              >
                <option value="">All source connections</option>
                {connections.map((conn) => (
                  <option key={conn.id} value={conn.id}>
                    Source: {conn.name}
                  </option>
                ))}
              </select>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex flex-wrap items-center gap-3">
                <select
                  value={destinationConnectionFilter}
                  onChange={(e) =>
                    onDestinationConnectionFilterChange(e.target.value)
                  }
                  aria-label="Filter by destination connection"
                  className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                >
                  <option value="">All destination connections</option>
                  {connections.map((conn) => (
                    <option key={conn.id} value={conn.id}>
                      Dest: {conn.name}
                    </option>
                  ))}
                </select>

                <label className="inline-flex cursor-pointer items-center gap-1.5 text-zinc-600 dark:text-zinc-300">
                  <input
                    type="checkbox"
                    checked={includeArchived}
                    onChange={(e) => onIncludeArchivedChange(e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-zinc-300 text-emerald-600 focus:ring-emerald-600"
                  />
                  <span>Include archived pipelines</span>
                </label>
              </div>

              {hasFilters && (
                <Button variant="ghost" size="sm" onClick={onClearFilters}>
                  Clear filters
                </Button>
              )}
            </div>
          </div>
        </CardHeader>

        <CardContent className="p-0">
          {error ? (
            <div className="flex flex-col items-center justify-center gap-3 px-6 py-12 text-center">
              <AlertCircle
                className="h-7 w-7 text-rose-500"
                aria-hidden="true"
              />
              <div className="space-y-1">
                <p className="text-sm font-medium text-zinc-900 dark:text-zinc-100">
                  Unable to load pipelines
                </p>
                <p className="text-xs text-zinc-500 dark:text-zinc-400">
                  {error}
                </p>
              </div>
              <Button variant="secondary" size="sm" onClick={onRefresh}>
                Retry
              </Button>
            </div>
          ) : isLoading ? (
            <div className="space-y-3 p-5">
              {[0, 1, 2].map((skeleton) => (
                <div
                  key={skeleton}
                  className="h-20 animate-pulse rounded-md border border-zinc-200/70 bg-zinc-100/70 dark:border-zinc-800 dark:bg-zinc-800/40"
                />
              ))}
            </div>
          ) : pipelines.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-3 px-6 py-14 text-center">
              <span className="flex h-10 w-10 items-center justify-center rounded-lg border border-zinc-200 bg-zinc-50 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
                <Workflow className="h-5 w-5" aria-hidden="true" />
              </span>
              <div className="max-w-md space-y-1">
                <p className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                  {hasFilters
                    ? 'No pipelines match your current filters'
                    : 'No pipelines defined yet'}
                </p>
                <p className="text-xs text-zinc-500 dark:text-zinc-400">
                  {hasFilters
                    ? 'Adjust search criteria or toggle archived visibility to inspect more pipelines.'
                    : 'Create a pipeline connecting a discovered source object and writable destination object via a validated mapping.'}
                </p>
              </div>
              {hasFilters ? (
                <Button variant="secondary" size="sm" onClick={onClearFilters}>
                  Reset filters
                </Button>
              ) : (
                <Button variant="primary" size="sm" onClick={onCreateNew}>
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Create First Pipeline</span>
                </Button>
              )}
            </div>
          ) : (
            <div className="divide-y divide-zinc-200/70 dark:divide-zinc-800">
              {pipelines.map((pipeline) => {
                const statusBadge = getPipelineStatusDisplay(
                  pipeline.status,
                  pipeline.isEnabled,
                )
                const srcConn =
                  pipeline.sourceConnection ??
                  (() => {
                    const found = connectionById.get(pipeline.sourceConnectionId)
                    return found
                      ? {
                          id: found.id,
                          name: found.name,
                          connectorType: found.type,
                          status: found.status,
                        }
                      : null
                  })()
                const dstConn =
                  pipeline.destinationConnection ??
                  (() => {
                    const found = connectionById.get(
                      pipeline.destinationConnectionId,
                    )
                    return found
                      ? {
                          id: found.id,
                          name: found.name,
                          connectorType: found.type,
                          status: found.status,
                        }
                      : null
                  })()

                const isBusy = busyPipelineId === pipeline.id
                const isArchived = pipeline.status === 'archived'
                const enableBlockedInvalid =
                  !pipeline.isEnabled && pipeline.status === 'invalid'
                const cannotEnableDirectly =
                  isArchived ||
                  isBusy ||
                  (pipeline.status === 'invalid' && pipeline.isEnabled) ||
                  enableBlockedInvalid

                return (
                  <div
                    key={pipeline.id}
                    className="flex flex-col gap-3 px-4 py-3.5 transition-colors hover:bg-zinc-50/70 lg:flex-row lg:items-center lg:justify-between dark:hover:bg-zinc-950/40"
                  >
                    <div className="min-w-0 flex-1 space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          onClick={() => onViewPipeline(pipeline)}
                          className="cursor-pointer truncate text-left text-sm font-semibold text-zinc-950 hover:text-emerald-700 focus-visible:underline focus-visible:outline-none dark:text-zinc-50 dark:hover:text-emerald-400"
                        >
                          {pipeline.name}
                        </button>
                        <Badge tone={statusBadge.tone} dot={statusBadge.dot}>
                          {statusBadge.label}
                        </Badge>
                        <Badge tone="zinc">v{pipeline.pipelineVersion}</Badge>
                        {!isArchived && (
                          <Badge tone={pipeline.isEnabled ? 'emerald' : 'amber'}>
                            {pipeline.isEnabled ? 'Enabled' : 'Disabled'}
                          </Badge>
                        )}
                        {pipeline.driftStatus?.requiresRevalidation &&
                          pipeline.status === 'ready' && (
                            <Badge tone="amber">
                              <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                              <span>Revalidation recommended</span>
                            </Badge>
                          )}
                      </div>

                      {pipeline.description && (
                        <p className="line-clamp-1 text-xs text-zinc-500 dark:text-zinc-400">
                          {pipeline.description}
                        </p>
                      )}

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-zinc-600 dark:text-zinc-300">
                        <span className="inline-flex items-center gap-1.5">
                          {srcConn && (
                            <ConnectorIcon
                              type={srcConn.connectorType}
                              size="sm"
                            />
                          )}
                          <span className="font-medium text-zinc-800 dark:text-zinc-200">
                            {srcConn?.name ?? 'Unknown source'}
                          </span>
                          <span className="font-mono text-[11px] text-zinc-500">
                            {pipeline.sourceObjectKey}
                          </span>
                        </span>

                        <ArrowRight
                          className="h-3.5 w-3.5 text-zinc-400"
                          aria-hidden="true"
                        />

                        <span className="inline-flex items-center gap-1.5">
                          {dstConn && (
                            <ConnectorIcon
                              type={dstConn.connectorType}
                              size="sm"
                            />
                          )}
                          <span className="font-medium text-zinc-800 dark:text-zinc-200">
                            {dstConn?.name ?? 'Unknown destination'}
                          </span>
                          <span className="font-mono text-[11px] text-zinc-500">
                            {pipeline.destinationObjectKey}
                          </span>
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                        <span>
                          Mapping:{' '}
                          <strong className="font-medium text-zinc-700 dark:text-zinc-200">
                            {pipeline.mapping?.name ?? pipeline.mappingId}
                          </strong>{' '}
                          ({pipeline.mapping?.status ?? 'unknown'})
                        </span>
                        <span>
                          Sync:{' '}
                          <strong className="font-medium text-zinc-700 dark:text-zinc-200">
                            {pipeline.syncMode === 'incremental'
                              ? `Incremental (${pipeline.syncConfig.cursorStrategy ?? 'cursor'})`
                              : 'Full sync'}
                          </strong>
                        </span>
                        <span>
                          Write:{' '}
                          <strong className="font-medium text-zinc-700 dark:text-zinc-200">
                            {pipeline.writeStrategy === 'upsert'
                              ? `Upsert (${pipeline.writeConfig.conflictKeyFields.join(', ')})`
                              : 'Insert only'}
                          </strong>
                        </span>
                        <span>
                          Validation:{' '}
                          {pipeline.validationSummary
                            ? pipeline.validationSummary.isValid
                              ? `Passed (${formatPipelineTimestamp(
                                  pipeline.validationSummary.validatedAt,
                                )})`
                              : `${pipeline.validationSummary.errorCount} error(s) (${formatPipelineTimestamp(
                                  pipeline.validationSummary.validatedAt,
                                )})`
                            : 'Not yet validated'}
                        </span>
                        <span>
                          Updated {formatPipelineTimestamp(pipeline.updatedAt)}
                        </span>
                      </div>
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                      {canRunPipelines &&
                        (() => {
                          const runElig = evaluatePipelineRunEligibility(
                            pipeline,
                            capByType,
                          )
                          return (
                            <Button
                              variant="primary"
                              size="sm"
                              disabled={!runElig.canRun || isBusy}
                              onClick={() => onRunPipeline(pipeline)}
                              title={
                                runElig.reason ??
                                'Execute a manual full-load sync run'
                              }
                            >
                              <Play className="h-3.5 w-3.5" aria-hidden="true" />
                              <span>Run</span>
                            </Button>
                          )
                        })()}

                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => onViewPipeline(pipeline)}
                        className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                      >
                        <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>View</span>
                      </Button>

                      {canWritePipelines && (
                        <>
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={isArchived || isBusy}
                            onClick={() => onEditPipeline(pipeline)}
                            title={
                              isArchived
                                ? 'Archived pipelines are immutable'
                                : 'Edit pipeline configuration'
                            }
                            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                          >
                            <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>Edit</span>
                          </Button>

                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={isArchived || isBusy}
                            onClick={() => onValidatePipeline(pipeline)}
                            title={
                              isArchived
                                ? 'Archived pipelines cannot be validated'
                                : 'Run authoritative backend validation'
                            }
                            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                          >
                            <ShieldCheck
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                            <span>Validate</span>
                          </Button>

                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={cannotEnableDirectly}
                            onClick={() => onToggleEnabled(pipeline)}
                            title={
                              isArchived
                                ? 'Archived pipelines cannot be enabled or disabled'
                                : pipeline.status === 'invalid'
                                  ? 'Fix validation issues and validate before enabling'
                                  : pipeline.isEnabled
                                    ? 'Disable pipeline'
                                    : 'Enable pipeline'
                            }
                            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                          >
                            <Power className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>
                              {pipeline.isEnabled ? 'Disable' : 'Enable'}
                            </span>
                          </Button>

                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={isArchived || isBusy}
                            onClick={() => onArchiveRequest(pipeline)}
                            title={
                              isArchived
                                ? 'Pipeline is already archived'
                                : 'Archive pipeline permanently'
                            }
                            className="text-amber-700 hover:bg-amber-50 hover:text-amber-800 dark:text-amber-400 dark:hover:bg-amber-950/30"
                          >
                            <Archive className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>Archive</span>
                          </Button>
                        </>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}

          {total > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-zinc-200/80 px-4 py-3 text-xs text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
              <span>
                Showing {rangeStart}–{rangeEnd} of {total} pipeline
                {total === 1 ? '' : 's'}
              </span>
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={!canPrev}
                  onClick={() => onPageChange(Math.max(0, offset - limit))}
                  className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  Previous
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={!canNext}
                  onClick={() => onPageChange(offset + limit)}
                  className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  Next
                </Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
