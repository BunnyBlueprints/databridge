import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertCircle, ArrowLeft, Loader2 } from 'lucide-react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { ArchivePipelineDialog } from '../components/pipelines/ArchivePipelineDialog.tsx'
import { PipelineDetailView } from '../components/pipelines/PipelineDetailView.tsx'
import { PipelineEditorView } from '../components/pipelines/PipelineEditorView.tsx'
import {
  PipelineListView,
  type PipelineEnabledFilter,
  type PipelineStatusFilter,
} from '../components/pipelines/PipelineListView.tsx'
import { ResetCursorDialog } from '../components/pipelines/ResetCursorDialog.tsx'
import { RunPipelineDialog } from '../components/pipelines/RunPipelineDialog.tsx'
import { Button } from '../components/ui/Button.tsx'
import {
  ConnectionApiClientError,
  listConnections,
} from '../services/connectionService.ts'
import {
  listMappings,
  MappingApiClientError,
} from '../services/mappingService.ts'
import {
  archivePipeline,
  disablePipeline,
  enablePipeline,
  getConnectorCapabilities,
  getPipeline,
  listPipelines,
  PipelineApiClientError,
  resetPipelineCursor,
  validatePipeline,
} from '../services/pipelineService.ts'
import { triggerPipelineRun } from '../services/runService.ts'
import type { Connection } from '../types/connection.ts'
import type { MappingRecord } from '../types/mapping.ts'
import type { ConnectorCapability, PipelineRecord } from '../types/pipeline.ts'

const PIPELINES_PAGE_LIMIT = 20

export function PipelinesPage() {
  const { pipelineId: routePipelineId } = useParams<{ pipelineId?: string }>()
  const location = useLocation()
  const navigate = useNavigate()

  const isCreateRoute = location.pathname === '/pipelines/new'
  const isEditRoute =
    Boolean(routePipelineId) && location.pathname.endsWith('/edit')
  const isDetailRoute = Boolean(routePipelineId) && !isEditRoute
  const viewMode: 'list' | 'create' | 'detail' | 'edit' = isCreateRoute
    ? 'create'
    : isEditRoute
      ? 'edit'
      : isDetailRoute
        ? 'detail'
        : 'list'

  const [connections, setConnections] = useState<Connection[]>([])
  const [mappings, setMappings] = useState<MappingRecord[]>([])
  const [capabilities, setCapabilities] = useState<ConnectorCapability[]>([])

  const [pipelines, setPipelines] = useState<PipelineRecord[]>([])
  const [totalPipelines, setTotalPipelines] = useState(0)
  const [offset, setOffset] = useState(0)

  const [searchQuery, setSearchQuery] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState<PipelineStatusFilter>('All')
  const [enabledFilter, setEnabledFilter] =
    useState<PipelineEnabledFilter>('All')
  const [includeArchived, setIncludeArchived] = useState(false)
  const [sourceConnFilter, setSourceConnFilter] = useState('')
  const [destConnFilter, setDestConnFilter] = useState('')

  const [isLoadingList, setIsLoadingList] = useState(true)
  const [isRefreshingList, setIsRefreshingList] = useState(false)
  const [listError, setListError] = useState<string | null>(null)
  const [busyPipelineId, setBusyPipelineId] = useState<string | null>(null)
  const [actionFeedback, setActionFeedback] = useState<{
    tone: 'emerald' | 'rose' | 'amber'
    message: string
  } | null>(null)

  const [activePipeline, setActivePipeline] = useState<PipelineRecord | null>(
    null,
  )
  const [isLoadingDetail, setIsLoadingDetail] = useState(false)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [isRefreshingDetail, setIsRefreshingDetail] = useState(false)
  const [isValidatingDetail, setIsValidatingDetail] = useState(false)
  const [isTogglingDetail, setIsTogglingDetail] = useState(false)
  const [detailActionError, setDetailActionError] = useState<string | null>(
    null,
  )
  const [detailConflictMessage, setDetailConflictMessage] = useState<
    string | null
  >(null)

  const [archivingPipeline, setArchivingPipeline] =
    useState<PipelineRecord | null>(null)
  const [isArchiving, setIsArchiving] = useState(false)
  const [archiveError, setArchiveError] = useState<string | null>(null)

  const [runningPipeline, setRunningPipeline] =
    useState<PipelineRecord | null>(null)
  const [isTriggeringRun, setIsTriggeringRun] = useState(false)
  const [runDialogError, setRunDialogError] = useState<string | null>(null)
  const [runHistoryRefreshSignal, setRunHistoryRefreshSignal] = useState(0)

  const [resettingCursorPipeline, setResettingCursorPipeline] =
    useState<PipelineRecord | null>(null)
  const [isResettingCursor, setIsResettingCursor] = useState(false)
  const [cursorResetError, setCursorResetError] = useState<string | null>(null)

  const listAbortRef = useRef<AbortController | null>(null)
  const detailAbortRef = useRef<AbortController | null>(null)
  const refDataAbortRef = useRef<AbortController | null>(null)
  const hasLoadedListOnceRef = useRef(false)

  useEffect(() => {
    const timer = globalThis.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim())
      setOffset(0)
    }, 180)
    return () => globalThis.clearTimeout(timer)
  }, [searchQuery])

  const loadReferenceData = useCallback(async () => {
    refDataAbortRef.current?.abort()
    const controller = new AbortController()
    refDataAbortRef.current = controller

    try {
      const [connRes, mapRes, capRes] = await Promise.all([
        listConnections({ limit: 200 }, { signal: controller.signal }),
        listMappings({ limit: 200 }, { signal: controller.signal }),
        getConnectorCapabilities({ signal: controller.signal }),
      ])
      if (controller.signal.aborted) return
      setConnections(connRes.items)
      setMappings(mapRes.items)
      setCapabilities(capRes)
    } catch (err) {
      if (
        (err instanceof ConnectionApiClientError ||
          err instanceof MappingApiClientError ||
          err instanceof PipelineApiClientError) &&
        err.isAborted
      ) {
        return
      }
    }
  }, [])

  const loadPipelinesList = useCallback(
    async (opts?: { isManualRefresh?: boolean }) => {
      listAbortRef.current?.abort()
      const controller = new AbortController()
      listAbortRef.current = controller

      if (!hasLoadedListOnceRef.current && !opts?.isManualRefresh) {
        setIsLoadingList(true)
      } else {
        setIsRefreshingList(true)
      }
      setListError(null)

      try {
        const res = await listPipelines(
          {
            ...(debouncedSearch ? { q: debouncedSearch } : {}),
            ...(statusFilter !== 'All' ? { status: statusFilter } : {}),
            ...(enabledFilter === 'enabled'
              ? { isEnabled: true }
              : enabledFilter === 'disabled'
                ? { isEnabled: false }
                : {}),
            ...(includeArchived ? { includeArchived: true } : {}),
            ...(sourceConnFilter
              ? { sourceConnectionId: sourceConnFilter }
              : {}),
            ...(destConnFilter
              ? { destinationConnectionId: destConnFilter }
              : {}),
            limit: PIPELINES_PAGE_LIMIT,
            offset,
          },
          { signal: controller.signal },
        )
        if (controller.signal.aborted) return
        hasLoadedListOnceRef.current = true
        setPipelines(res.items)
        setTotalPipelines(res.total)
      } catch (err) {
        if (err instanceof PipelineApiClientError && err.isAborted) return
        setListError(
          err instanceof Error
            ? err.message
            : 'Unable to load saved pipelines.',
        )
      } finally {
        if (!controller.signal.aborted) {
          setIsLoadingList(false)
          setIsRefreshingList(false)
        }
      }
    },
    [
      debouncedSearch,
      statusFilter,
      enabledFilter,
      includeArchived,
      sourceConnFilter,
      destConnFilter,
      offset,
    ],
  )

  const loadPipelineDetail = useCallback(
    async (pipelineId: string, opts?: { isManualRefresh?: boolean }) => {
      detailAbortRef.current?.abort()
      const controller = new AbortController()
      detailAbortRef.current = controller

      if (opts?.isManualRefresh) {
        setIsRefreshingDetail(true)
      } else {
        setIsLoadingDetail(true)
      }
      setDetailError(null)
      setDetailActionError(null)
      setDetailConflictMessage(null)

      try {
        const record = await getPipeline(pipelineId, {
          signal: controller.signal,
        })
        if (controller.signal.aborted) return
        setActivePipeline(record)
      } catch (err) {
        if (err instanceof PipelineApiClientError && err.isAborted) return
        setDetailError(
          err instanceof Error
            ? err.message
            : 'Unable to load the selected pipeline.',
        )
      } finally {
        if (!controller.signal.aborted) {
          setIsLoadingDetail(false)
          setIsRefreshingDetail(false)
        }
      }
    },
    [],
  )

  useEffect(() => {
    void loadReferenceData()
    return () => {
      refDataAbortRef.current?.abort()
      listAbortRef.current?.abort()
      detailAbortRef.current?.abort()
    }
  }, [loadReferenceData])

  useEffect(() => {
    if (viewMode === 'list') {
      void loadPipelinesList()
    }
  }, [viewMode, loadPipelinesList])

  useEffect(() => {
    if ((viewMode === 'detail' || viewMode === 'edit') && routePipelineId) {
      void loadPipelineDetail(routePipelineId)
    } else if (viewMode === 'create') {
      setActivePipeline(null)
      setDetailError(null)
      setIsLoadingDetail(false)
    }
  }, [viewMode, routePipelineId, loadPipelineDetail])

  const handleListValidate = async (pipeline: PipelineRecord) => {
    setBusyPipelineId(pipeline.id)
    setActionFeedback(null)
    try {
      const res = await validatePipeline(pipeline.id, pipeline.pipelineVersion)
      setActionFeedback({
        tone: res.status === 'ready' ? 'emerald' : 'amber',
        message:
          res.status === 'ready'
            ? `"${pipeline.name}" validated successfully and is Ready.`
            : `"${pipeline.name}" validation finished with status=${res.status} (${res.validationSummary.errorCount} error(s)).`,
      })
      await loadPipelinesList({ isManualRefresh: true })
    } catch (err) {
      setActionFeedback({
        tone: 'rose',
        message:
          err instanceof Error
            ? err.message
            : `Unable to validate "${pipeline.name}".`,
      })
    } finally {
      setBusyPipelineId(null)
    }
  }

  const handleListToggleEnabled = async (pipeline: PipelineRecord) => {
    setBusyPipelineId(pipeline.id)
    setActionFeedback(null)
    try {
      const updated = pipeline.isEnabled
        ? await disablePipeline(pipeline.id, pipeline.pipelineVersion)
        : await enablePipeline(pipeline.id, pipeline.pipelineVersion)
      setActionFeedback({
        tone: 'emerald',
        message: updated.isEnabled
          ? `"${updated.name}" enabled (${updated.status}). Run Validate to promote to Ready.`
          : `"${updated.name}" disabled.`,
      })
      await loadPipelinesList({ isManualRefresh: true })
    } catch (err) {
      setActionFeedback({
        tone: 'rose',
        message:
          err instanceof Error
            ? err.message
            : `Unable to update enabled state for "${pipeline.name}".`,
      })
      await loadPipelinesList({ isManualRefresh: true })
    } finally {
      setBusyPipelineId(null)
    }
  }

  const handleDetailValidate = async () => {
    if (!activePipeline) return
    setIsValidatingDetail(true)
    setDetailActionError(null)
    setDetailConflictMessage(null)
    try {
      await validatePipeline(activePipeline.id, activePipeline.pipelineVersion)
      await loadPipelineDetail(activePipeline.id, { isManualRefresh: true })
    } catch (err) {
      if (
        err instanceof PipelineApiClientError &&
        err.errorCode === 'PIPELINE_VERSION_CONFLICT'
      ) {
        setDetailConflictMessage(err.message)
      } else {
        setDetailActionError(
          err instanceof Error ? err.message : 'Unable to validate pipeline.',
        )
      }
    } finally {
      setIsValidatingDetail(false)
    }
  }

  const handleDetailToggleEnabled = async () => {
    if (!activePipeline) return
    setIsTogglingDetail(true)
    setDetailActionError(null)
    setDetailConflictMessage(null)
    try {
      const updated = activePipeline.isEnabled
        ? await disablePipeline(
            activePipeline.id,
            activePipeline.pipelineVersion,
          )
        : await enablePipeline(
            activePipeline.id,
            activePipeline.pipelineVersion,
          )
      setActivePipeline(updated)
    } catch (err) {
      if (
        err instanceof PipelineApiClientError &&
        err.errorCode === 'PIPELINE_VERSION_CONFLICT'
      ) {
        setDetailConflictMessage(err.message)
      } else {
        setDetailActionError(
          err instanceof Error
            ? err.message
            : 'Unable to update pipeline enabled state.',
        )
      }
    } finally {
      setIsTogglingDetail(false)
    }
  }

  const handleConfirmArchive = async (pipeline: PipelineRecord) => {
    setIsArchiving(true)
    setArchiveError(null)
    try {
      const archived = await archivePipeline(
        pipeline.id,
        pipeline.pipelineVersion,
      )
      setArchivingPipeline(null)
      if (activePipeline?.id === archived.id) {
        setActivePipeline(archived)
      }
      setActionFeedback({
        tone: 'amber',
        message: `"${archived.name}" has been permanently archived.`,
      })
      if (viewMode === 'list') {
        await loadPipelinesList({ isManualRefresh: true })
      }
    } catch (err) {
      setArchiveError(
        err instanceof Error
          ? err.message
          : 'Unable to archive the selected pipeline.',
      )
    } finally {
      setIsArchiving(false)
    }
  }

  const handleConfirmRun = async (pipeline: PipelineRecord) => {
    setIsTriggeringRun(true)
    setRunDialogError(null)
    try {
      const startedRun = await triggerPipelineRun(pipeline.id, {
        expectedVersion: pipeline.pipelineVersion,
      })
      setRunningPipeline(null)
      setRunHistoryRefreshSignal((prev) => prev + 1)
      setActionFeedback({
        tone: 'emerald',
        message: `Execution run ${startedRun.id.slice(0, 8)} (${startedRun.status}) triggered for "${pipeline.name}".`,
      })
      if (viewMode === 'list') {
        navigate(`/pipelines/${pipeline.id}`)
      } else if (viewMode === 'detail') {
        await loadPipelineDetail(pipeline.id, { isManualRefresh: true })
      }
    } catch (err) {
      setRunDialogError(
        err instanceof Error
          ? err.message
          : 'Unable to trigger manual pipeline execution.',
      )
    } finally {
      setIsTriggeringRun(false)
    }
  }

  const handleConfirmResetCursor = async (
    pipeline: PipelineRecord,
    reason?: string,
  ) => {
    setIsResettingCursor(true)
    setCursorResetError(null)
    try {
      await resetPipelineCursor(pipeline.id, {
        expectedVersion: pipeline.pipelineVersion,
        reason: reason?.trim() || undefined,
      })
      setResettingCursorPipeline(null)
      await loadPipelineDetail(pipeline.id, { isManualRefresh: true })
      setActionFeedback({
        tone: 'amber',
        message: `Incremental cursor state reset for "${pipeline.name}". Next incremental run will start fresh.`,
      })
    } catch (err) {
      setCursorResetError(
        err instanceof Error
          ? err.message
          : 'Unable to reset incremental cursor state.',
      )
    } finally {
      setIsResettingCursor(false)
    }
  }

  const renderBody = () => {
    if (viewMode === 'create') {
      return (
        <PipelineEditorView
          key="new-pipeline"
          connections={connections}
          mappings={mappings}
          capabilities={capabilities}
          initialPipeline={null}
          onBackToList={() => navigate('/pipelines')}
          onPipelineSaved={(record) => {
            setActivePipeline(record)
          }}
          onViewDetail={(record) => navigate(`/pipelines/${record.id}`)}
        />
      )
    }

    if (viewMode === 'detail' || viewMode === 'edit') {
      if (isLoadingDetail) {
        return (
          <div className="flex flex-col items-center justify-center gap-3 rounded-lg border border-zinc-200 bg-white px-6 py-16 dark:border-zinc-800 dark:bg-zinc-900">
            <Loader2
              className="h-6 w-6 animate-spin text-emerald-600"
              aria-hidden="true"
            />
            <p className="text-xs text-zinc-500 dark:text-zinc-400">
              Loading pipeline configuration…
            </p>
          </div>
        )
      }

      if (detailError || !activePipeline) {
        return (
          <div className="flex flex-col items-center justify-center gap-3 rounded-lg border border-zinc-200 bg-white px-6 py-14 text-center dark:border-zinc-800 dark:bg-zinc-900">
            <AlertCircle
              className="h-7 w-7 text-rose-500"
              aria-hidden="true"
            />
            <p className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
              Unable to load pipeline
            </p>
            <p className="text-xs text-zinc-500 dark:text-zinc-400">
              {detailError ?? 'Pipeline could not be found.'}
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

      if (viewMode === 'edit') {
        return (
          <PipelineEditorView
            key={`edit-${activePipeline.id}`}
            connections={connections}
            mappings={mappings}
            capabilities={capabilities}
            initialPipeline={activePipeline}
            onBackToList={() => navigate('/pipelines')}
            onPipelineSaved={(record) => setActivePipeline(record)}
            onViewDetail={(record) => navigate(`/pipelines/${record.id}`)}
          />
        )
      }

      return (
        <PipelineDetailView
          pipeline={activePipeline}
          capabilities={capabilities}
          runHistoryRefreshSignal={runHistoryRefreshSignal}
          isValidating={isValidatingDetail}
          isTogglingEnabled={isTogglingDetail}
          isRefreshing={isRefreshingDetail}
          actionError={detailActionError}
          versionConflictMessage={detailConflictMessage}
          onBackToList={() => navigate('/pipelines')}
          onEdit={() => navigate(`/pipelines/${activePipeline.id}/edit`)}
          onValidate={handleDetailValidate}
          onToggleEnabled={handleDetailToggleEnabled}
          onRunPipeline={() => {
            setRunDialogError(null)
            setRunningPipeline(activePipeline)
          }}
          onResetCursorRequest={() => {
            setCursorResetError(null)
            setResettingCursorPipeline(activePipeline)
          }}
          onActiveRunSettled={() => {
            if (activePipeline) {
              void loadPipelineDetail(activePipeline.id, {
                isManualRefresh: true,
              })
            }
          }}
          onArchiveRequest={() => {
            setArchiveError(null)
            setArchivingPipeline(activePipeline)
          }}
          onReloadLatest={() =>
            void loadPipelineDetail(activePipeline.id, {
              isManualRefresh: true,
            })
          }
        />
      )
    }

    return (
      <PipelineListView
        pipelines={pipelines}
        total={totalPipelines}
        limit={PIPELINES_PAGE_LIMIT}
        offset={offset}
        connections={connections}
        capabilities={capabilities}
        searchQuery={searchQuery}
        statusFilter={statusFilter}
        enabledFilter={enabledFilter}
        includeArchived={includeArchived}
        sourceConnectionFilter={sourceConnFilter}
        destinationConnectionFilter={destConnFilter}
        isLoading={isLoadingList}
        isRefreshing={isRefreshingList}
        busyPipelineId={busyPipelineId}
        error={listError}
        actionFeedback={actionFeedback}
        onDismissFeedback={() => setActionFeedback(null)}
        onSearchChange={setSearchQuery}
        onStatusFilterChange={(next) => {
          setStatusFilter(next)
          setOffset(0)
        }}
        onEnabledFilterChange={(next) => {
          setEnabledFilter(next)
          setOffset(0)
        }}
        onIncludeArchivedChange={(next) => {
          setIncludeArchived(next)
          setOffset(0)
        }}
        onSourceConnectionFilterChange={(next) => {
          setSourceConnFilter(next)
          setOffset(0)
        }}
        onDestinationConnectionFilterChange={(next) => {
          setDestConnFilter(next)
          setOffset(0)
        }}
        onClearFilters={() => {
          setSearchQuery('')
          setDebouncedSearch('')
          setStatusFilter('All')
          setEnabledFilter('All')
          setIncludeArchived(false)
          setSourceConnFilter('')
          setDestConnFilter('')
          setOffset(0)
        }}
        onPageChange={(nextOffset) => setOffset(nextOffset)}
        onRefresh={() => {
          void loadReferenceData()
          void loadPipelinesList({ isManualRefresh: true })
        }}
        onCreateNew={() => navigate('/pipelines/new')}
        onViewPipeline={(p) => navigate(`/pipelines/${p.id}`)}
        onEditPipeline={(p) => navigate(`/pipelines/${p.id}/edit`)}
        onValidatePipeline={(p) => void handleListValidate(p)}
        onToggleEnabled={(p) => void handleListToggleEnabled(p)}
        onRunPipeline={(p) => {
          setRunDialogError(null)
          setRunningPipeline(p)
        }}
        onArchiveRequest={(p) => {
          setArchiveError(null)
          setArchivingPipeline(p)
        }}
      />
    )
  }

  return (
    <>
      {renderBody()}
      <ArchivePipelineDialog
        pipeline={archivingPipeline}
        isArchiving={isArchiving}
        errorMessage={archiveError}
        onCancel={() => {
          if (!isArchiving) {
            setArchivingPipeline(null)
            setArchiveError(null)
          }
        }}
        onConfirmArchive={(p) => void handleConfirmArchive(p)}
      />
      <RunPipelineDialog
        pipeline={runningPipeline}
        capabilities={capabilities}
        isTriggering={isTriggeringRun}
        errorMessage={runDialogError}
        onCancel={() => {
          if (!isTriggeringRun) {
            setRunningPipeline(null)
            setRunDialogError(null)
          }
        }}
        onConfirmRun={(p) => void handleConfirmRun(p)}
      />
      <ResetCursorDialog
        pipeline={resettingCursorPipeline}
        isResetting={isResettingCursor}
        errorMessage={cursorResetError}
        onCancel={() => {
          if (!isResettingCursor) {
            setResettingCursorPipeline(null)
            setCursorResetError(null)
          }
        }}
        onConfirmReset={(p, reason) =>
          void handleConfirmResetCursor(p, reason)
        }
      />
    </>
  )
}
