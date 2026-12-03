import {
  AlertCircle,
  AlertTriangle,
  Archive,
  ArrowLeft,
  ArrowRight,
  Info,
  Pencil,
  Play,
  Power,
  RefreshCw,
} from 'lucide-react'
import { Link } from 'react-router-dom'
import { PERMISSIONS } from '../../types/auth.ts'
import type { ConnectorCapability, PipelineRecord } from '../../types/pipeline.ts'
import { useAuth } from '../auth/AuthContext.tsx'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { ConnectorIcon } from '../ui/ConnectorIcon.tsx'
import { ConnectorCapabilityBanner } from './ConnectorCapabilityBanner.tsx'
import { PipelineCursorPanel } from './PipelineCursorPanel.tsx'
import { PipelineSchedulePanel } from './PipelineSchedulePanel.tsx'
import { PipelineMonitoringSummaryPanel } from '../monitoring/PipelineMonitoringSummaryPanel.tsx'
import { PipelineRunHistoryPanel } from './PipelineRunHistoryPanel.tsx'
import { PipelineValidationPanel } from './PipelineValidationPanel.tsx'
import {
  formatPipelineTimestamp,
  getPipelineStatusDisplay,
} from './pipelineHelpers.ts'
import { evaluatePipelineRunEligibility } from './runHelpers.ts'

interface PipelineDetailViewProps {
  pipeline: PipelineRecord
  capabilities: ConnectorCapability[]
  runHistoryRefreshSignal?: number
  isValidating: boolean
  isTogglingEnabled: boolean
  isRefreshing: boolean
  actionError: string | null
  versionConflictMessage: string | null
  onBackToList: () => void
  onEdit: () => void
  onValidate: () => void
  onToggleEnabled: () => void
  onRunPipeline: () => void
  onResetCursorRequest: () => void
  onActiveRunSettled?: () => void
  onArchiveRequest: () => void
  onReloadLatest: () => void
}

export function PipelineDetailView({
  pipeline,
  capabilities,
  runHistoryRefreshSignal = 0,
  isValidating,
  isTogglingEnabled,
  isRefreshing,
  actionError,
  versionConflictMessage,
  onBackToList,
  onEdit,
  onValidate,
  onToggleEnabled,
  onRunPipeline,
  onResetCursorRequest,
  onActiveRunSettled,
  onArchiveRequest,
  onReloadLatest,
}: PipelineDetailViewProps) {
  const { hasPermission } = useAuth()
  const canWritePipelines = hasPermission(PERMISSIONS.PIPELINES_WRITE)
  const canRunPipelines = hasPermission(PERMISSIONS.RUNS_EXECUTE)
  const statusBadge = getPipelineStatusDisplay(
    pipeline.status,
    pipeline.isEnabled,
  )
  const isArchived = pipeline.status === 'archived'
  const isBusy = isValidating || isTogglingEnabled || isRefreshing
  const cannotEnableInvalid = pipeline.status === 'invalid'

  const capByType = new Map(capabilities.map((c) => [c.connectorType, c]))
  const runEligibility = evaluatePipelineRunEligibility(pipeline, capByType)
  const srcCap = pipeline.sourceConnection
    ? capByType.get(pipeline.sourceConnection.connectorType)
    : undefined
  const dstCap = pipeline.destinationConnection
    ? capByType.get(pipeline.destinationConnection.connectorType)
    : undefined

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="ghost"
              size="sm"
              onClick={onBackToList}
              className="px-2 dark:text-zinc-300"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Pipelines</span>
            </Button>
            <span className="text-zinc-300 dark:text-zinc-700">/</span>
            <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-50">
              {pipeline.name}
            </h1>
            <Badge tone={statusBadge.tone} dot={statusBadge.dot}>
              {statusBadge.label}
            </Badge>
            <Badge tone="zinc">v{pipeline.pipelineVersion}</Badge>
            {!isArchived && (
              <Badge tone={pipeline.isEnabled ? 'emerald' : 'amber'}>
                {pipeline.isEnabled ? 'Enabled' : 'Disabled'}
              </Badge>
            )}
          </div>
          {pipeline.description && (
            <p className="text-sm text-zinc-500 dark:text-zinc-400">
              {pipeline.description}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={isBusy}
            onClick={onReloadLatest}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          {canWritePipelines && (
            <>
              <Button
                variant="secondary"
                size="sm"
                disabled={isArchived || isBusy}
                onClick={onEdit}
                title={
                  isArchived
                    ? 'Archived pipelines cannot be edited'
                    : 'Edit pipeline definition'
                }
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Edit</span>
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={isArchived || isBusy || cannotEnableInvalid}
                onClick={onToggleEnabled}
                title={
                  cannotEnableInvalid
                    ? 'Invalid pipelines cannot be enabled until validation passes'
                    : pipeline.isEnabled
                      ? 'Disable pipeline'
                      : 'Enable pipeline'
                }
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                <Power className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{pipeline.isEnabled ? 'Disable' : 'Enable'}</span>
              </Button>
              <Button
                variant="secondary"
                size="sm"
                disabled={isArchived || isBusy}
                onClick={onValidate}
                className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                <span>{isValidating ? 'Validating…' : 'Revalidate'}</span>
              </Button>
            </>
          )}
          {canRunPipelines && (
            <Button
              variant="primary"
              size="sm"
              disabled={!runEligibility.canRun || isBusy}
              onClick={onRunPipeline}
              title={
                runEligibility.reason ?? 'Execute a manual full-load sync run'
              }
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Run Pipeline</span>
            </Button>
          )}
          {canWritePipelines && (
            <Button
              variant="ghost"
              size="sm"
              disabled={isArchived || isBusy}
              onClick={onArchiveRequest}
              className="text-amber-700 hover:bg-amber-50 hover:text-amber-800 dark:text-amber-400 dark:hover:bg-amber-950/30"
            >
              <Archive className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Archive</span>
            </Button>
          )}
        </div>
      </div>

      {versionConflictMessage && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <div className="flex items-start gap-2">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{versionConflictMessage}</span>
          </div>
          <Button variant="secondary" size="sm" onClick={onReloadLatest}>
            Reload Latest Version
          </Button>
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{actionError}</span>
        </div>
      )}

      {cannotEnableInvalid && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-lg border border-rose-200/80 bg-rose-50/70 px-4 py-2.5 text-xs text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>
            This pipeline is marked <strong>Invalid</strong> and cannot be enabled
            until configuration errors are fixed and backend validation passes.
          </span>
        </div>
      )}

      {isArchived && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-lg border border-zinc-200 bg-zinc-50 px-4 py-2.5 text-xs text-zinc-700 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300"
        >
          <Archive className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>
            Archived on {formatPipelineTimestamp(pipeline.archivedAt)}. This
            pipeline is permanently immutable and excluded from default listings.
          </span>
        </div>
      )}

      <div className="flex items-start gap-2 rounded-lg border border-zinc-200/80 bg-zinc-50/70 px-4 py-2.5 text-xs text-zinc-600 dark:border-zinc-800 dark:bg-zinc-950/60 dark:text-zinc-400">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-zinc-500" aria-hidden="true" />
        <span>
          <strong className="font-medium text-zinc-800 dark:text-zinc-200">
            Manual Pipeline Execution:
          </strong>{' '}
          {runEligibility.canRun
            ? pipeline.syncMode === 'incremental'
              ? 'Ready for manual incremental runs using committed cursor state, bounded batches, and deterministic transforms.'
              : 'Ready for manual full-load runs with bounded batches and deterministic field transforms.'
            : (runEligibility.reason ??
              'This pipeline is not eligible for execution.')}
        </span>
      </div>

      <PipelineValidationPanel
        status={pipeline.status}
        isEnabled={pipeline.isEnabled}
        validationSummary={pipeline.validationSummary}
        driftStatus={pipeline.driftStatus}
        mappingId={pipeline.mappingId}
        sourceConnectionId={pipeline.sourceConnectionId}
        destinationConnectionId={pipeline.destinationConnectionId}
        isValidating={isValidating}
        onValidate={isArchived ? undefined : onValidate}
      />

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="px-4 py-3 dark:border-zinc-800">
            <CardTitle className="dark:text-zinc-100">
              Source & Destination Topology
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4 p-4 text-xs">
            <div className="flex flex-col gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/60 p-3 dark:border-zinc-800 dark:bg-zinc-950/50">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  {pipeline.sourceConnection && (
                    <ConnectorIcon
                      type={pipeline.sourceConnection.connectorType}
                      size="sm"
                    />
                  )}
                  <div>
                    <div className="text-[11px] font-medium text-zinc-500">
                      Source
                    </div>
                    <div className="font-semibold text-zinc-900 dark:text-zinc-100">
                      {pipeline.sourceConnection?.name ??
                        pipeline.sourceConnectionId}
                    </div>
                  </div>
                </div>
                <Link
                  to={`/data-explorer?connectionId=${encodeURIComponent(pipeline.sourceConnectionId)}`}
                  className="text-[11px] font-medium text-emerald-700 underline underline-offset-2 hover:text-emerald-800 dark:text-emerald-400"
                >
                  Explore schema →
                </Link>
              </div>
              <div className="font-mono text-xs text-zinc-800 dark:text-zinc-200">
                Object: {pipeline.sourceObjectKey}
              </div>
              <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                Current snapshot:{' '}
                <span className="font-mono">
                  {pipeline.driftStatus?.currentSourceFingerprint?.slice(0, 12) ??
                    'undiscovered'}
                </span>
                {' · '}Validated snapshot:{' '}
                <span className="font-mono">
                  {pipeline.lastValidatedSourceFingerprint?.slice(0, 12) ?? 'none'}
                </span>
              </div>
            </div>

            <div className="flex justify-center">
              <ArrowRight
                className="h-4 w-4 rotate-90 text-zinc-400"
                aria-hidden="true"
              />
            </div>

            <div className="flex flex-col gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/60 p-3 dark:border-zinc-800 dark:bg-zinc-950/50">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  {pipeline.destinationConnection && (
                    <ConnectorIcon
                      type={pipeline.destinationConnection.connectorType}
                      size="sm"
                    />
                  )}
                  <div>
                    <div className="text-[11px] font-medium text-zinc-500">
                      Destination
                    </div>
                    <div className="font-semibold text-zinc-900 dark:text-zinc-100">
                      {pipeline.destinationConnection?.name ??
                        pipeline.destinationConnectionId}
                    </div>
                  </div>
                </div>
                <Link
                  to={`/data-explorer?connectionId=${encodeURIComponent(pipeline.destinationConnectionId)}`}
                  className="text-[11px] font-medium text-emerald-700 underline underline-offset-2 hover:text-emerald-800 dark:text-emerald-400"
                >
                  Explore schema →
                </Link>
              </div>
              <div className="font-mono text-xs text-zinc-800 dark:text-zinc-200">
                Object: {pipeline.destinationObjectKey}
              </div>
              <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                Current snapshot:{' '}
                <span className="font-mono">
                  {pipeline.driftStatus?.currentDestinationFingerprint?.slice(
                    0,
                    12,
                  ) ?? 'undiscovered'}
                </span>
                {' · '}Validated snapshot:{' '}
                <span className="font-mono">
                  {pipeline.lastValidatedDestinationFingerprint?.slice(0, 12) ??
                    'none'}
                </span>
              </div>
            </div>
          </CardContent>
        </Card>

        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardHeader className="px-4 py-3 dark:border-zinc-800">
            <CardTitle className="dark:text-zinc-100">
              Mapping, Sync & Write Configuration
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4 p-4 text-xs">
            <div className="rounded-md border border-zinc-200/80 bg-zinc-50/60 p-3 dark:border-zinc-800 dark:bg-zinc-950/50">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-[11px] font-medium text-zinc-500">
                    Attached Mapping
                  </div>
                  <div className="mt-0.5 flex items-center gap-2">
                    <span className="font-semibold text-zinc-900 dark:text-zinc-100">
                      {pipeline.mapping?.name ?? pipeline.mappingId}
                    </span>
                    {pipeline.mapping && (
                      <Badge
                        tone={
                          pipeline.mapping.status === 'valid'
                            ? 'emerald'
                            : pipeline.mapping.status === 'invalid'
                              ? 'rose'
                              : 'slate'
                        }
                      >
                        {pipeline.mapping.status} (v
                        {pipeline.mapping.mappingVersion})
                      </Badge>
                    )}
                  </div>
                </div>
                <Link
                  to={`/mapping-studio?mappingId=${encodeURIComponent(pipeline.mappingId)}`}
                  className="text-[11px] font-medium text-emerald-700 underline underline-offset-2 hover:text-emerald-800 dark:text-emerald-400"
                >
                  Open Mapping Studio →
                </Link>
              </div>
              {pipeline.mapping && (
                <p className="mt-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                  {pipeline.mapping.ruleCount} mapping rule
                  {pipeline.mapping.ruleCount === 1 ? '' : 's'}
                  {pipeline.lastValidatedMappingVersion !== null
                    ? ` · Pipeline validated at mapping v${pipeline.lastValidatedMappingVersion}`
                    : ''}
                </p>
              )}
            </div>

            <dl className="grid grid-cols-2 gap-x-4 gap-y-2.5 rounded-md border border-zinc-200/80 p-3 dark:border-zinc-800">
              <div>
                <dt className="text-[11px] text-zinc-500">Sync Mode</dt>
                <dd className="mt-0.5 font-semibold text-zinc-900 dark:text-zinc-100">
                  {pipeline.syncMode === 'incremental'
                    ? 'Incremental'
                    : 'Full sync'}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Write Strategy</dt>
                <dd className="mt-0.5 font-semibold text-zinc-900 dark:text-zinc-100">
                  {pipeline.writeStrategy === 'upsert' ? 'Upsert' : 'Insert only'}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Batch Size / Timeout</dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {pipeline.syncConfig.batchSize} rows /{' '}
                  {pipeline.syncConfig.batchTimeoutSeconds}s
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">
                  Max Retries / Commit Per Batch
                </dt>
                <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                  {pipeline.syncConfig.maxRetries} /{' '}
                  {pipeline.writeConfig.commitPerBatch ? 'Yes' : 'No'}
                </dd>
              </div>
              {pipeline.syncMode === 'incremental' && (
                <>
                  <div>
                    <dt className="text-[11px] text-zinc-500">Cursor Field</dt>
                    <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                      {pipeline.syncConfig.cursorFieldPath ?? 'None'}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[11px] text-zinc-500">
                      Cursor Strategy / Lookback
                    </dt>
                    <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                      {pipeline.syncConfig.cursorStrategy ?? 'N/A'} /{' '}
                      {pipeline.syncConfig.lookbackWindowSeconds}s
                    </dd>
                  </div>
                </>
              )}
              {pipeline.writeStrategy === 'upsert' ? (
                <div className="col-span-2">
                  <dt className="text-[11px] text-zinc-500">
                    Upsert Conflict Key Fields
                  </dt>
                  <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                    {pipeline.writeConfig.conflictKeyFields.join(', ') || 'None'}
                  </dd>
                </div>
              ) : (
                <div className="col-span-2">
                  <dt className="text-[11px] text-zinc-500">
                    Insert Conflict Behavior
                  </dt>
                  <dd className="mt-0.5 font-mono text-zinc-800 dark:text-zinc-200">
                    {pipeline.writeConfig.conflictBehavior}
                  </dd>
                </div>
              )}
              <div>
                <dt className="text-[11px] text-zinc-500">Created</dt>
                <dd className="mt-0.5 text-zinc-800 dark:text-zinc-200">
                  {formatPipelineTimestamp(pipeline.createdAt)}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-zinc-500">Last Updated</dt>
                <dd className="mt-0.5 text-zinc-800 dark:text-zinc-200">
                  {formatPipelineTimestamp(pipeline.updatedAt)}
                </dd>
              </div>
            </dl>
          </CardContent>
        </Card>
      </div>

      <PipelineCursorPanel
        pipeline={pipeline}
        isBusy={isBusy}
        onResetCursorRequest={onResetCursorRequest}
      />

      <PipelineSchedulePanel
        pipeline={pipeline}
        refreshSignal={runHistoryRefreshSignal}
      />

      <PipelineMonitoringSummaryPanel
        pipelineId={pipeline.id}
        refreshSignal={runHistoryRefreshSignal}
      />

      <PipelineRunHistoryPanel
        pipelineId={pipeline.id}
        refreshSignal={runHistoryRefreshSignal}
        onActiveRunSettled={onActiveRunSettled}
      />

      {(srcCap || dstCap) && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {srcCap && (
            <ConnectorCapabilityBanner role="source" capability={srcCap} />
          )}
          {dstCap && (
            <ConnectorCapabilityBanner role="destination" capability={dstCap} />
          )}
        </div>
      )}
    </div>
  )
}
