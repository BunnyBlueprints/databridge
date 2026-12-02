import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Check,
  CheckCircle2,
  Compass,
  Loader2,
  RefreshCw,
  Save,
  ShieldCheck,
  Workflow,
} from 'lucide-react'
import { Link } from 'react-router-dom'
import {
  createPipeline,
  getPipeline,
  PipelineApiClientError,
  updatePipeline,
  validatePipeline,
} from '../../services/pipelineService.ts'
import {
  getConnectionSchema,
  getSchemaObjectFields,
  SchemaApiClientError,
} from '../../services/schemaService.ts'
import type { Connection } from '../../types/connection.ts'
import type { MappingRecord } from '../../types/mapping.ts'
import type {
  ConnectorCapability,
  IncrementalCursorStrategy,
  InsertConflictBehavior,
  PipelineRecord,
  PipelineStatus,
  PipelineSyncMode,
  PipelineValidationSummary,
  PipelineWriteStrategy,
} from '../../types/pipeline.ts'
import type { SchemaField, SchemaObjectSummary } from '../../types/schema.ts'
import { Badge } from '../ui/Badge.tsx'
import { Button } from '../ui/Button.tsx'
import { Card, CardContent, CardHeader, CardTitle } from '../ui/Card.tsx'
import { ConnectorCapabilityBanner } from './ConnectorCapabilityBanner.tsx'
import { PipelineValidationPanel } from './PipelineValidationPanel.tsx'
import {
  buildCreatePipelinePayload,
  buildPartialPipelineUpdatePayload,
  filterMappingsForPipeline,
  getEligibleCursorFields,
  getPipelineStatusDisplay,
  pipelineRecordToFormState,
  validatePipelineFormBeforeSubmit,
  type PipelineEditorFormState,
} from './pipelineHelpers.ts'

interface SideSchemaState {
  isLoadingObjects: boolean
  objectsError: string | null
  schemaNotDiscovered: boolean
  objects: SchemaObjectSummary[]
  isLoadingFields: boolean
  fieldsError: string | null
  fields: SchemaField[]
}

const EMPTY_SIDE_STATE: SideSchemaState = {
  isLoadingObjects: false,
  objectsError: null,
  schemaNotDiscovered: false,
  objects: [],
  isLoadingFields: false,
  fieldsError: null,
  fields: [],
}

type EditorStepId =
  | 'basic'
  | 'source'
  | 'destination'
  | 'mapping'
  | 'sync'
  | 'review'

const STEPS: Array<{ id: EditorStepId; label: string; title: string }> = [
  { id: 'basic', label: 'A', title: 'Basic Info' },
  { id: 'source', label: 'B', title: 'Source' },
  { id: 'destination', label: 'C', title: 'Destination' },
  { id: 'mapping', label: 'D', title: 'Mapping' },
  { id: 'sync', label: 'E', title: 'Sync & Write' },
  { id: 'review', label: 'F', title: 'Review & Validate' },
]

interface PipelineEditorViewProps {
  connections: Connection[]
  mappings: MappingRecord[]
  capabilities: ConnectorCapability[]
  initialPipeline: PipelineRecord | null
  onBackToList: () => void
  onPipelineSaved: (record: PipelineRecord) => void
  onViewDetail?: (record: PipelineRecord) => void
}

export function PipelineEditorView({
  connections,
  mappings,
  capabilities,
  initialPipeline,
  onBackToList,
  onPipelineSaved,
  onViewDetail,
}: PipelineEditorViewProps) {
  const [savedPipeline, setSavedPipeline] = useState<PipelineRecord | null>(
    initialPipeline,
  )
  const [form, setForm] = useState<PipelineEditorFormState>(() =>
    pipelineRecordToFormState(initialPipeline),
  )
  const [activeStep, setActiveStep] = useState<EditorStepId>(
    initialPipeline ? 'review' : 'basic',
  )
  const [status, setStatus] = useState<PipelineStatus>(
    initialPipeline?.status ?? 'draft',
  )
  const [isEnabled, setIsEnabled] = useState<boolean>(
    initialPipeline?.isEnabled ?? true,
  )
  const [validationSummary, setValidationSummary] =
    useState<PipelineValidationSummary | null>(
      initialPipeline?.validationSummary ?? null,
    )

  const [sourceSchema, setSourceSchema] =
    useState<SideSchemaState>(EMPTY_SIDE_STATE)
  const [destSchema, setDestSchema] =
    useState<SideSchemaState>(EMPTY_SIDE_STATE)

  const [isSaving, setIsSaving] = useState(false)
  const [isValidating, setIsValidating] = useState(false)
  const [isReloading, setIsReloading] = useState(false)
  const [saveMessage, setSaveMessage] = useState<string | null>(null)
  const [editorError, setEditorError] = useState<string | null>(null)
  const [versionConflictError, setVersionConflictError] = useState<
    string | null
  >(null)

  const capabilityByType = useMemo(
    () => new Map(capabilities.map((c) => [c.connectorType, c])),
    [capabilities],
  )
  const connectionById = useMemo(
    () => new Map(connections.map((c) => [c.id, c])),
    [connections],
  )

  const selectedSourceConn = connectionById.get(form.sourceConnectionId)
  const selectedDestConn = connectionById.get(form.destinationConnectionId)
  const sourceCapability = selectedSourceConn
    ? capabilityByType.get(selectedSourceConn.type)
    : undefined
  const destCapability = selectedDestConn
    ? capabilityByType.get(selectedDestConn.type)
    : undefined

  const selectedDestObject = useMemo(
    () =>
      destSchema.objects.find((o) => o.objectKey === form.destinationObjectKey) ??
      null,
    [destSchema.objects, form.destinationObjectKey],
  )

  const matchingMappings = useMemo(
    () => filterMappingsForPipeline(mappings, form),
    [mappings, form],
  )

  const selectedMapping = useMemo(
    () => mappings.find((m) => m.id === form.mappingId) ?? null,
    [mappings, form.mappingId],
  )

  const eligibleCursorFields = useMemo(
    () => getEligibleCursorFields(sourceSchema.fields, form.cursorStrategy),
    [sourceSchema.fields, form.cursorStrategy],
  )

  const loadObjectsForSide = useCallback(
    async (
      side: 'source' | 'destination',
      connectionId: string,
      signal: AbortSignal,
    ) => {
      const setState = side === 'source' ? setSourceSchema : setDestSchema

      if (!connectionId) {
        setState(EMPTY_SIDE_STATE)
        return
      }

      setState((prev) => ({
        ...prev,
        isLoadingObjects: true,
        objectsError: null,
        schemaNotDiscovered: false,
      }))

      try {
        const snapshot = await getConnectionSchema(connectionId, { signal })
        if (signal.aborted) return
        setState((prev) => ({
          ...prev,
          isLoadingObjects: false,
          schemaNotDiscovered: false,
          objects: snapshot.objects,
        }))
      } catch (err) {
        if (err instanceof SchemaApiClientError && err.isAborted) return
        const notDiscovered =
          err instanceof SchemaApiClientError && err.status === 404
        setState((prev) => ({
          ...prev,
          isLoadingObjects: false,
          schemaNotDiscovered: notDiscovered,
          objectsError: notDiscovered
            ? null
            : err instanceof Error
              ? err.message
              : 'Unable to load discovered objects.',
          objects: [],
          fields: [],
        }))
      }
    },
    [],
  )

  const loadFieldsForSide = useCallback(
    async (
      side: 'source' | 'destination',
      connectionId: string,
      objectSummary: SchemaObjectSummary | undefined,
      signal: AbortSignal,
    ) => {
      const setState = side === 'source' ? setSourceSchema : setDestSchema

      if (!connectionId || !objectSummary) {
        setState((prev) => ({ ...prev, isLoadingFields: false, fields: [] }))
        return
      }

      setState((prev) => ({
        ...prev,
        isLoadingFields: true,
        fieldsError: null,
      }))

      try {
        const detail = await getSchemaObjectFields(
          connectionId,
          objectSummary.id,
          { limit: 500 },
          { signal },
        )
        if (signal.aborted) return
        setState((prev) => ({
          ...prev,
          isLoadingFields: false,
          fields: detail.fields,
        }))
      } catch (err) {
        if (err instanceof SchemaApiClientError && err.isAborted) return
        setState((prev) => ({
          ...prev,
          isLoadingFields: false,
          fieldsError:
            err instanceof Error
              ? err.message
              : 'Unable to inspect object fields.',
          fields: [],
        }))
      }
    },
    [],
  )

  useEffect(() => {
    const controller = new AbortController()
    void loadObjectsForSide('source', form.sourceConnectionId, controller.signal)
    return () => controller.abort()
  }, [form.sourceConnectionId, loadObjectsForSide])

  useEffect(() => {
    const controller = new AbortController()
    void loadObjectsForSide(
      'destination',
      form.destinationConnectionId,
      controller.signal,
    )
    return () => controller.abort()
  }, [form.destinationConnectionId, loadObjectsForSide])

  useEffect(() => {
    const controller = new AbortController()
    const obj = sourceSchema.objects.find(
      (o) => o.objectKey === form.sourceObjectKey,
    )
    void loadFieldsForSide(
      'source',
      form.sourceConnectionId,
      obj,
      controller.signal,
    )
    return () => controller.abort()
  }, [
    form.sourceConnectionId,
    form.sourceObjectKey,
    sourceSchema.objects,
    loadFieldsForSide,
  ])

  useEffect(() => {
    const controller = new AbortController()
    const obj = destSchema.objects.find(
      (o) => o.objectKey === form.destinationObjectKey,
    )
    void loadFieldsForSide(
      'destination',
      form.destinationConnectionId,
      obj,
      controller.signal,
    )
    return () => controller.abort()
  }, [
    form.destinationConnectionId,
    form.destinationObjectKey,
    destSchema.objects,
    loadFieldsForSide,
  ])

  const saveDraftInternal = async (): Promise<PipelineRecord | null> => {
    const precheckError = validatePipelineFormBeforeSubmit(
      form,
      capabilityByType,
      selectedSourceConn?.type,
      selectedDestConn?.type,
    )
    if (precheckError) {
      setEditorError(precheckError)
      return null
    }

    setIsSaving(true)
    setEditorError(null)
    setSaveMessage(null)
    setVersionConflictError(null)

    try {
      let persisted: PipelineRecord
      if (savedPipeline) {
        const updatePayload = buildPartialPipelineUpdatePayload(
          savedPipeline,
          form,
        )
        persisted = await updatePipeline(savedPipeline.id, updatePayload)
      } else {
        const createPayload = buildCreatePipelinePayload(form)
        persisted = await createPipeline(createPayload)
      }

      setSavedPipeline(persisted)
      setForm(pipelineRecordToFormState(persisted))
      setStatus(persisted.status)
      setIsEnabled(persisted.isEnabled)
      setValidationSummary(persisted.validationSummary)
      onPipelineSaved(persisted)
      return persisted
    } catch (err) {
      if (
        err instanceof PipelineApiClientError &&
        err.errorCode === 'PIPELINE_VERSION_CONFLICT'
      ) {
        setVersionConflictError(err.message)
      } else {
        setEditorError(
          err instanceof Error
            ? err.message
            : 'Unable to save pipeline configuration.',
        )
      }
      return null
    } finally {
      setIsSaving(false)
    }
  }

  const handleSaveAsDraft = async () => {
    const persisted = await saveDraftInternal()
    if (persisted) {
      setSaveMessage(
        `Saved "${persisted.name}" (v${persisted.pipelineVersion}) in ${persisted.status} state.`,
      )
    }
  }

  const handleSaveAndValidate = async () => {
    const persisted = await saveDraftInternal()
    if (!persisted) return

    setIsValidating(true)
    setEditorError(null)
    setVersionConflictError(null)
    try {
      const valResp = await validatePipeline(
        persisted.id,
        persisted.pipelineVersion,
      )
      const latest = await getPipeline(persisted.id)
      setSavedPipeline(latest)
      setStatus(latest.status)
      setIsEnabled(latest.isEnabled)
      setValidationSummary(valResp.validationSummary)
      onPipelineSaved(latest)
      setSaveMessage(
        valResp.status === 'ready'
          ? `Pipeline validated and marked Ready (v${latest.pipelineVersion}).`
          : `Saved and validated: status is ${valResp.status} (${valResp.validationSummary.errorCount} error(s)).`,
      )
    } catch (err) {
      if (
        err instanceof PipelineApiClientError &&
        err.errorCode === 'PIPELINE_VERSION_CONFLICT'
      ) {
        setVersionConflictError(err.message)
      } else {
        setEditorError(
          err instanceof Error
            ? err.message
            : 'Pipeline was saved, but backend validation failed.',
        )
      }
    } finally {
      setIsValidating(false)
    }
  }

  const handleReloadLatest = async () => {
    if (!savedPipeline) return
    setIsReloading(true)
    setVersionConflictError(null)
    setEditorError(null)
    try {
      const latest = await getPipeline(savedPipeline.id)
      setSavedPipeline(latest)
      setForm(pipelineRecordToFormState(latest))
      setStatus(latest.status)
      setIsEnabled(latest.isEnabled)
      setValidationSummary(latest.validationSummary)
      onPipelineSaved(latest)
      setSaveMessage(`Reloaded latest version v${latest.pipelineVersion}.`)
    } catch (err) {
      setEditorError(
        err instanceof Error
          ? err.message
          : 'Unable to reload latest pipeline version.',
      )
    } finally {
      setIsReloading(false)
    }
  }

  const toggleConflictKey = (fieldPath: string) => {
    setForm((prev) => {
      const exists = prev.conflictKeyFields.includes(fieldPath)
      const next = exists
        ? prev.conflictKeyFields.filter((item) => item !== fieldPath)
        : [...prev.conflictKeyFields, fieldPath]
      return { ...prev, conflictKeyFields: next }
    })
  }

  const stepIndex = STEPS.findIndex((s) => s.id === activeStep)
  const statusDisplay = getPipelineStatusDisplay(status, isEnabled)
  const isArchived = status === 'archived'

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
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
            {savedPipeline ? `Edit ${savedPipeline.name}` : 'Create Pipeline'}
          </h1>
          <Badge tone={statusDisplay.tone} dot={statusDisplay.dot}>
            {statusDisplay.label}
          </Badge>
          {savedPipeline && (
            <Badge tone="zinc">v{savedPipeline.pipelineVersion}</Badge>
          )}
        </div>

        {savedPipeline && onViewDetail && (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => onViewDetail(savedPipeline)}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            View Detail Page
          </Button>
        )}
      </div>

      {/* Step Indicator */}
      <nav
        aria-label="Pipeline editor steps"
        className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6"
      >
        {STEPS.map((step, idx) => {
          const isActive = step.id === activeStep
          return (
            <button
              key={step.id}
              type="button"
              onClick={() => setActiveStep(step.id)}
              aria-current={isActive ? 'step' : undefined}
              className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-left text-xs transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
                isActive
                  ? 'border-emerald-600 bg-emerald-50/70 text-emerald-900 dark:border-emerald-500 dark:bg-emerald-950/30 dark:text-emerald-200'
                  : 'border-zinc-200 bg-white text-zinc-600 hover:border-zinc-300 hover:bg-zinc-50 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300'
              }`}
            >
              <span
                className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold ${
                  isActive
                    ? 'bg-emerald-600 text-white'
                    : idx < stepIndex
                      ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300'
                      : 'bg-zinc-100 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400'
                }`}
              >
                {idx < stepIndex ? (
                  <Check className="h-3 w-3" aria-hidden="true" />
                ) : (
                  step.label
                )}
              </span>
              <span className="truncate font-medium">{step.title}</span>
            </button>
          )
        })}
      </nav>

      {versionConflictError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <div className="flex items-start gap-2">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{versionConflictError}</span>
          </div>
          <Button
            variant="secondary"
            size="sm"
            disabled={isReloading}
            onClick={handleReloadLatest}
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isReloading ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Reload Latest Version</span>
          </Button>
        </div>
      )}

      {editorError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{editorError}</span>
        </div>
      )}

      {saveMessage && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs text-emerald-900 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200"
        >
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{saveMessage}</span>
        </div>
      )}

      {/* Step Content */}
      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader className="px-5 py-3.5 dark:border-zinc-800">
          <CardTitle className="dark:text-zinc-100">
            Step {STEPS[stepIndex]?.label}: {STEPS[stepIndex]?.title}
          </CardTitle>
        </CardHeader>

        <CardContent className="space-y-4 p-5 text-xs">
          {activeStep === 'basic' && (
            <div className="max-w-xl space-y-4">
              <div>
                <label
                  htmlFor="pipeline-name-input"
                  className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                >
                  Pipeline Name <span className="text-rose-600">*</span>
                </label>
                <input
                  id="pipeline-name-input"
                  type="text"
                  maxLength={120}
                  disabled={isArchived}
                  value={form.name}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, name: e.target.value }))
                  }
                  placeholder="e.g., Customers Postgres to Warehouse"
                  className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
                <p className="mt-1 text-[11px] text-zinc-500">
                  Case-insensitively unique identifier (max 120 characters).
                </p>
              </div>

              <div>
                <label
                  htmlFor="pipeline-description-input"
                  className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                >
                  Description
                </label>
                <textarea
                  id="pipeline-description-input"
                  rows={3}
                  maxLength={500}
                  disabled={isArchived}
                  value={form.description}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, description: e.target.value }))
                  }
                  placeholder="Optional purpose, SLA expectations, or dataset notes…"
                  className="w-full rounded-md border border-zinc-200 bg-white p-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
            </div>
          )}

          {activeStep === 'source' && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div>
                  <label
                    htmlFor="pipeline-source-conn"
                    className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                  >
                    Source Connection <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="pipeline-source-conn"
                    disabled={isArchived}
                    value={form.sourceConnectionId}
                    onChange={(e) =>
                      setForm((prev) => ({
                        ...prev,
                        sourceConnectionId: e.target.value,
                        sourceObjectKey: '',
                        mappingId: '',
                        cursorFieldPath: '',
                      }))
                    }
                    className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="">Select source connection…</option>
                    {connections.map((conn) => (
                      <option key={conn.id} value={conn.id}>
                        {conn.name} ({conn.type})
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="pipeline-source-object"
                    className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                  >
                    Source Discovered Object{' '}
                    <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="pipeline-source-object"
                    disabled={
                      isArchived ||
                      !form.sourceConnectionId ||
                      sourceSchema.isLoadingObjects
                    }
                    value={form.sourceObjectKey}
                    onChange={(e) =>
                      setForm((prev) => ({
                        ...prev,
                        sourceObjectKey: e.target.value,
                        mappingId: '',
                        cursorFieldPath: '',
                      }))
                    }
                    className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="">
                      {sourceSchema.isLoadingObjects
                        ? 'Loading objects…'
                        : 'Select source object…'}
                    </option>
                    {sourceSchema.objects.map((obj) => (
                      <option key={obj.id} value={obj.objectKey}>
                        {obj.objectKey} ({obj.objectType}, {obj.fieldCount}{' '}
                        fields)
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              {sourceSchema.schemaNotDiscovered && form.sourceConnectionId && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2.5 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
                  <div className="flex items-center gap-2">
                    <Compass className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>
                      No discovered schema snapshot found for the selected
                      source connection. Discover schema in Data Explorer first.
                    </span>
                  </div>
                  <Link
                    to={`/data-explorer?connectionId=${encodeURIComponent(form.sourceConnectionId)}`}
                    className="font-semibold underline underline-offset-2"
                  >
                    Discover in Data Explorer →
                  </Link>
                </div>
              )}

              {sourceSchema.objectsError && (
                <p className="text-rose-600">{sourceSchema.objectsError}</p>
              )}

              {sourceCapability && (
                <ConnectorCapabilityBanner
                  role="source"
                  capability={sourceCapability}
                />
              )}
            </div>
          )}

          {activeStep === 'destination' && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div>
                  <label
                    htmlFor="pipeline-dest-conn"
                    className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                  >
                    Destination Connection{' '}
                    <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="pipeline-dest-conn"
                    disabled={isArchived}
                    value={form.destinationConnectionId}
                    onChange={(e) =>
                      setForm((prev) => ({
                        ...prev,
                        destinationConnectionId: e.target.value,
                        destinationObjectKey: '',
                        mappingId: '',
                        conflictKeyFields: [],
                      }))
                    }
                    className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="">Select destination connection…</option>
                    {connections.map((conn) => (
                      <option key={conn.id} value={conn.id}>
                        {conn.name} ({conn.type})
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="pipeline-dest-object"
                    className="mb-1.5 block font-medium text-zinc-800 dark:text-zinc-200"
                  >
                    Destination Discovered Object{' '}
                    <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="pipeline-dest-object"
                    disabled={
                      isArchived ||
                      !form.destinationConnectionId ||
                      destSchema.isLoadingObjects
                    }
                    value={form.destinationObjectKey}
                    onChange={(e) =>
                      setForm((prev) => ({
                        ...prev,
                        destinationObjectKey: e.target.value,
                        mappingId: '',
                        conflictKeyFields: [],
                      }))
                    }
                    className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="">
                      {destSchema.isLoadingObjects
                        ? 'Loading objects…'
                        : 'Select destination object…'}
                    </option>
                    {destSchema.objects.map((obj) => (
                      <option key={obj.id} value={obj.objectKey}>
                        {obj.objectKey} ({obj.objectType}, {obj.fieldCount}{' '}
                        fields)
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              {selectedDestObject &&
                destCapability &&
                !destCapability.supportedObjectTypesForWrite.includes(
                  selectedDestObject.objectType,
                ) && (
                  <div className="flex items-start gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200">
                    <AlertCircle
                      className="mt-0.5 h-4 w-4 shrink-0"
                      aria-hidden="true"
                    />
                    <span>
                      Selected object type{' '}
                      <strong className="font-mono">
                        {selectedDestObject.objectType}
                      </strong>{' '}
                      is read-only for {destCapability.connectorType} and will
                      fail backend validation as a write destination.
                    </span>
                  </div>
                )}

              {destSchema.schemaNotDiscovered && form.destinationConnectionId && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2.5 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
                  <div className="flex items-center gap-2">
                    <Compass className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>
                      Destination connection schema has not been discovered yet.
                    </span>
                  </div>
                  <Link
                    to={`/data-explorer?connectionId=${encodeURIComponent(form.destinationConnectionId)}`}
                    className="font-semibold underline underline-offset-2"
                  >
                    Discover in Data Explorer →
                  </Link>
                </div>
              )}

              {destCapability && (
                <ConnectorCapabilityBanner
                  role="destination"
                  capability={destCapability}
                />
              )}
            </div>
          )}

          {activeStep === 'mapping' && (
            <div className="space-y-4">
              {!form.sourceConnectionId ||
              !form.sourceObjectKey ||
              !form.destinationConnectionId ||
              !form.destinationObjectKey ? (
                <div className="rounded-md border border-zinc-200 bg-zinc-50 p-4 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-950/50 dark:text-zinc-300">
                  Select both source and destination connections and objects in
                  Steps B and C to view compatible saved mappings.
                </div>
              ) : matchingMappings.length === 0 ? (
                <div className="flex flex-col items-start gap-3 rounded-md border border-amber-200 bg-amber-50/70 p-4 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
                  <div className="flex items-center gap-2 font-semibold">
                    <Workflow className="h-4 w-4" aria-hidden="true" />
                    <span>No matching mapping found for these endpoints</span>
                  </div>
                  <p>
                    Create and validate a mapping linking{' '}
                    <span className="font-mono">{form.sourceObjectKey}</span> →{' '}
                    <span className="font-mono">
                      {form.destinationObjectKey}
                    </span>{' '}
                    in Mapping Studio.
                  </p>
                  <Link
                    to="/mapping-studio"
                    className="font-semibold text-emerald-700 underline underline-offset-2 dark:text-emerald-400"
                  >
                    Open Mapping Studio →
                  </Link>
                </div>
              ) : (
                <div className="space-y-3">
                  <label
                    htmlFor="pipeline-mapping-select"
                    className="block font-medium text-zinc-800 dark:text-zinc-200"
                  >
                    Select Field Mapping ({matchingMappings.length} matching){' '}
                    <span className="text-rose-600">*</span>
                  </label>
                  <select
                    id="pipeline-mapping-select"
                    disabled={isArchived}
                    value={form.mappingId}
                    onChange={(e) =>
                      setForm((prev) => ({ ...prev, mappingId: e.target.value }))
                    }
                    className="h-9 w-full max-w-xl rounded-md border border-zinc-200 bg-white px-3 text-xs text-zinc-900 focus:border-emerald-600 focus:ring-1 focus:ring-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="">Select mapping…</option>
                    {matchingMappings.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name} — {m.status} (v{m.mappingVersion},{' '}
                        {m.rules.length} rules)
                      </option>
                    ))}
                  </select>

                  {selectedMapping && (
                    <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3 dark:border-zinc-800 dark:bg-zinc-950/60">
                      <div className="space-y-1">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold text-zinc-900 dark:text-zinc-100">
                            {selectedMapping.name}
                          </span>
                          <Badge
                            tone={
                              selectedMapping.status === 'valid'
                                ? 'emerald'
                                : selectedMapping.status === 'invalid'
                                  ? 'rose'
                                  : 'slate'
                            }
                          >
                            {selectedMapping.status}
                          </Badge>
                          <Badge tone="zinc">
                            v{selectedMapping.mappingVersion}
                          </Badge>
                        </div>
                        <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
                          {selectedMapping.rules.length} rule(s)
                          {selectedMapping.status !== 'valid'
                            ? ' — Only mappings with backend status=valid allow a pipeline to become Ready.'
                            : ' — Mapping is validated and eligible.'}
                        </p>
                      </div>
                      <Link
                        to={`/mapping-studio?mappingId=${encodeURIComponent(selectedMapping.id)}`}
                        className="font-medium text-emerald-700 underline underline-offset-2 dark:text-emerald-400"
                      >
                        Inspect or Fix in Mapping Studio →
                      </Link>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {activeStep === 'sync' && (
            <div className="space-y-6">
              {/* Sync Mode */}
              <div className="space-y-3">
                <h3 className="font-semibold text-zinc-900 dark:text-zinc-100">
                  Synchronization Mode
                </h3>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {(
                    [
                      {
                        id: 'full',
                        title: 'Full Sync',
                        desc: 'Reads the full source dataset in bounded batches on each run.',
                        disabled: false,
                      },
                      {
                        id: 'incremental',
                        title: 'Incremental Sync',
                        desc: 'Reads records using an ordered timestamp or monotonic ID cursor.',
                        disabled:
                          Boolean(sourceCapability) &&
                          !sourceCapability?.supportsIncrementalTimestamp &&
                          !sourceCapability?.supportsIncrementalMonotonicId,
                      },
                    ] as Array<{
                      id: PipelineSyncMode
                      title: string
                      desc: string
                      disabled: boolean
                    }>
                  ).map((modeOpt) => {
                    const checked = form.syncMode === modeOpt.id
                    return (
                      <label
                        key={modeOpt.id}
                        className={`flex cursor-pointer items-start gap-2.5 rounded-md border p-3 ${
                          checked
                            ? 'border-emerald-600 bg-emerald-50/60 dark:border-emerald-500 dark:bg-emerald-950/30'
                            : 'border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-950/40'
                        } ${modeOpt.disabled || isArchived ? 'opacity-60' : ''}`}
                      >
                        <input
                          type="radio"
                          name="syncMode"
                          value={modeOpt.id}
                          disabled={modeOpt.disabled || isArchived}
                          checked={checked}
                          onChange={() =>
                            setForm((prev) => ({
                              ...prev,
                              syncMode: modeOpt.id,
                            }))
                          }
                          className="mt-0.5 text-emerald-600 focus:ring-emerald-600"
                        />
                        <div>
                          <div className="font-semibold text-zinc-900 dark:text-zinc-100">
                            {modeOpt.title}
                          </div>
                          <div className="mt-0.5 text-[11px] text-zinc-500 dark:text-zinc-400">
                            {modeOpt.desc}
                          </div>
                        </div>
                      </label>
                    )
                  })}
                </div>

                {form.syncMode === 'incremental' && (
                  <div className="grid grid-cols-1 gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3.5 md:grid-cols-2 dark:border-zinc-800 dark:bg-zinc-950/50">
                    <div>
                      <label
                        htmlFor="pipeline-cursor-strategy"
                        className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                      >
                        Cursor Strategy <span className="text-rose-600">*</span>
                      </label>
                      <select
                        id="pipeline-cursor-strategy"
                        disabled={isArchived}
                        value={form.cursorStrategy}
                        onChange={(e) => {
                          const nextStrat = e.target
                            .value as IncrementalCursorStrategy
                          setForm((prev) => ({
                            ...prev,
                            cursorStrategy: nextStrat,
                            lookbackWindowSeconds:
                              nextStrat === 'monotonic_id'
                                ? 0
                                : prev.lookbackWindowSeconds,
                          }))
                        }}
                        className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                      >
                        <option value="timestamp">
                          Timestamp (datetime / date)
                        </option>
                        <option value="monotonic_id">
                          Monotonic ID (integer / number)
                        </option>
                      </select>
                    </div>

                    <div>
                      <label
                        htmlFor="pipeline-cursor-field"
                        className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                      >
                        Cursor Field Path{' '}
                        <span className="text-rose-600">*</span>
                      </label>
                      {sourceSchema.fields.length > 0 ? (
                        <select
                          id="pipeline-cursor-field"
                          disabled={isArchived}
                          value={form.cursorFieldPath}
                          onChange={(e) =>
                            setForm((prev) => ({
                              ...prev,
                              cursorFieldPath: e.target.value,
                            }))
                          }
                          className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                        >
                          <option value="">
                            Select compatible source field…
                          </option>
                          {eligibleCursorFields.map((f) => (
                            <option key={f.id} value={f.fieldPath}>
                              {f.fieldPath} ({f.canonicalType}
                              {f.nullable ? ', nullable' : ''})
                            </option>
                          ))}
                          {sourceSchema.fields
                            .filter(
                              (f) =>
                                !eligibleCursorFields.some(
                                  (elig) => elig.fieldPath === f.fieldPath,
                                ),
                            )
                            .map((f) => (
                              <option key={f.id} value={f.fieldPath}>
                                {f.fieldPath} ({f.canonicalType} — incompatible)
                              </option>
                            ))}
                        </select>
                      ) : (
                        <input
                          id="pipeline-cursor-field"
                          type="text"
                          disabled={isArchived}
                          value={form.cursorFieldPath}
                          onChange={(e) =>
                            setForm((prev) => ({
                              ...prev,
                              cursorFieldPath: e.target.value,
                            }))
                          }
                          placeholder="e.g., updated_at or id"
                          className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                        />
                      )}
                      <p className="mt-1 text-[11px] text-zinc-500">
                        {form.cursorStrategy === 'timestamp'
                          ? 'Timestamp incremental uses inclusive >= comparison so records sharing a timestamp are not skipped; requires upsert or unique skip handling.'
                          : 'Monotonic ID incremental uses strict > after the first run and requires a non-nullable integer or decimal source field.'}
                      </p>
                    </div>

                    {form.cursorStrategy === 'timestamp' && (
                      <div>
                        <label
                          htmlFor="pipeline-lookback-seconds"
                          className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                        >
                          Lookback Window (seconds)
                        </label>
                        <input
                          id="pipeline-lookback-seconds"
                          type="number"
                          min={0}
                          max={86400}
                          disabled={isArchived}
                          value={form.lookbackWindowSeconds}
                          onChange={(e) =>
                            setForm((prev) => ({
                              ...prev,
                              lookbackWindowSeconds: Number(e.target.value),
                            }))
                          }
                          className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                        />
                        <p className="mt-0.5 text-[11px] text-zinc-500">
                          Lookback &gt; 0 requires idempotent upsert or unique
                          skip handling.
                        </p>
                      </div>
                    )}

                    <div>
                      <label
                        htmlFor="pipeline-initial-cursor"
                        className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                      >
                        Initial Cursor Value (optional)
                      </label>
                      <input
                        id="pipeline-initial-cursor"
                        type="text"
                        disabled={isArchived}
                        value={form.initialCursorValue}
                        onChange={(e) =>
                          setForm((prev) => ({
                            ...prev,
                            initialCursorValue: e.target.value,
                          }))
                        }
                        placeholder={
                          form.cursorStrategy === 'timestamp'
                            ? 'e.g., 2026-11-01T00:00:00Z'
                            : 'e.g., 1000'
                        }
                        className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                      />
                    </div>

                    {initialPipeline?.cursorState?.hasCursorState && (
                      <div className="md:col-span-2 rounded border border-amber-200/80 bg-amber-50/70 px-3 py-2 text-[11px] text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200">
                        Existing committed cursor{' '}
                        <code className="font-mono font-semibold">
                          {initialPipeline.cursorState.lastCommittedCursor ??
                            'unset'}
                        </code>
                        . Editing source stream, mapping, cursor settings, or
                        write strategy preserves this cursor until you reset it
                        explicitly from the pipeline detail page.
                      </div>
                    )}
                  </div>
                )}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div>
                    <label
                      htmlFor="pipeline-batch-size"
                      className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                    >
                      Batch Size (1–5000)
                    </label>
                    <input
                      id="pipeline-batch-size"
                      type="number"
                      min={1}
                      max={5000}
                      disabled={isArchived}
                      value={form.batchSize}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          batchSize: Number(e.target.value),
                        }))
                      }
                      className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="pipeline-batch-timeout"
                      className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                    >
                      Batch Timeout (seconds)
                    </label>
                    <input
                      id="pipeline-batch-timeout"
                      type="number"
                      min={1}
                      max={300}
                      step={0.5}
                      disabled={isArchived}
                      value={form.batchTimeoutSeconds}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          batchTimeoutSeconds: Number(e.target.value),
                        }))
                      }
                      className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="pipeline-max-retries"
                      className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                    >
                      Max Retries (0–5)
                    </label>
                    <input
                      id="pipeline-max-retries"
                      type="number"
                      min={0}
                      max={5}
                      disabled={isArchived}
                      value={form.maxRetries}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          maxRetries: Number(e.target.value),
                        }))
                      }
                      className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 focus:border-emerald-600 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                    />
                  </div>
                </div>
              </div>

              {/* Write Strategy */}
              <div className="space-y-3 border-t border-zinc-200/80 pt-4 dark:border-zinc-800">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="font-semibold text-zinc-900 dark:text-zinc-100">
                    Destination Write Strategy
                  </h3>
                  <span className="text-[11px] text-zinc-500">
                    Replace Dataset is deferred in v1 for data-loss safety.
                  </span>
                </div>

                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {(
                    [
                      {
                        id: 'upsert',
                        title: 'Upsert (Idempotent)',
                        desc: 'Updates matching conflict keys and inserts new rows safely across retries.',
                        disabled:
                          Boolean(destCapability) &&
                          !destCapability?.supportsUpsert,
                      },
                      {
                        id: 'insert_only',
                        title: 'Insert Only',
                        desc: 'Appends records cleanly; repeated full syncs risk duplicates unless destination keys block them.',
                        disabled:
                          Boolean(destCapability) &&
                          !destCapability?.supportsInsertOnly,
                      },
                    ] as Array<{
                      id: PipelineWriteStrategy
                      title: string
                      desc: string
                      disabled: boolean
                    }>
                  ).map((opt) => {
                    const checked = form.writeStrategy === opt.id
                    return (
                      <label
                        key={opt.id}
                        className={`flex cursor-pointer items-start gap-2.5 rounded-md border p-3 ${
                          checked
                            ? 'border-emerald-600 bg-emerald-50/60 dark:border-emerald-500 dark:bg-emerald-950/30'
                            : 'border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-950/40'
                        } ${opt.disabled || isArchived ? 'opacity-60' : ''}`}
                      >
                        <input
                          type="radio"
                          name="writeStrategy"
                          value={opt.id}
                          disabled={opt.disabled || isArchived}
                          checked={checked}
                          onChange={() =>
                            setForm((prev) => ({
                              ...prev,
                              writeStrategy: opt.id,
                              conflictKeyFields:
                                opt.id === 'insert_only'
                                  ? []
                                  : prev.conflictKeyFields,
                            }))
                          }
                          className="mt-0.5 text-emerald-600 focus:ring-emerald-600"
                        />
                        <div>
                          <div className="font-semibold text-zinc-900 dark:text-zinc-100">
                            {opt.title}
                          </div>
                          <div className="mt-0.5 text-[11px] text-zinc-500 dark:text-zinc-400">
                            {opt.desc}
                          </div>
                        </div>
                      </label>
                    )
                  })}
                </div>

                {form.writeStrategy === 'upsert' ? (
                  <div className="space-y-2 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3.5 dark:border-zinc-800 dark:bg-zinc-950/50">
                    <div className="font-medium text-zinc-800 dark:text-zinc-200">
                      Select Conflict Key Fields{' '}
                      <span className="text-rose-600">*</span>
                    </div>
                    <p className="text-[11px] text-zinc-500 dark:text-zinc-400">
                      Upsert keys must exist on the destination, be uniquely
                      indexed (PK/Unique or Mongo _id), and be mapped in your
                      attached mapping.
                    </p>
                    {destSchema.fields.length > 0 ? (
                      <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                        {destSchema.fields.map((field) => {
                          const selected = form.conflictKeyFields.includes(
                            field.fieldPath,
                          )
                          const isUnique =
                            field.primaryKey ||
                            field.uniqueKey ||
                            (selectedDestConn?.type === 'MongoDB' &&
                              field.fieldPath === '_id')
                          return (
                            <label
                              key={field.id}
                              className="flex cursor-pointer items-center gap-2 rounded border border-zinc-200 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-800 dark:bg-zinc-900"
                            >
                              <input
                                type="checkbox"
                                disabled={isArchived}
                                checked={selected}
                                onChange={() =>
                                  toggleConflictKey(field.fieldPath)
                                }
                                className="h-3.5 w-3.5 rounded border-zinc-300 text-emerald-600 focus:ring-emerald-600"
                              />
                              <span className="truncate font-mono text-zinc-900 dark:text-zinc-100">
                                {field.fieldPath}
                              </span>
                              {field.primaryKey && (
                                <Badge tone="emerald">PK</Badge>
                              )}
                              {!field.primaryKey && isUnique && (
                                <Badge tone="slate">Unique</Badge>
                              )}
                            </label>
                          )
                        })}
                      </div>
                    ) : (
                      <input
                        type="text"
                        disabled={isArchived}
                        value={form.conflictKeyFields.join(', ')}
                        onChange={(e) =>
                          setForm((prev) => ({
                            ...prev,
                            conflictKeyFields: e.target.value
                              .split(',')
                              .map((s) => s.trim())
                              .filter(Boolean),
                          }))
                        }
                        placeholder="Comma-separated key field paths (e.g., id)"
                        className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                      />
                    )}
                  </div>
                ) : (
                  <div className="space-y-3 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3.5 dark:border-zinc-800 dark:bg-zinc-950/50">
                    <div>
                      <label
                        htmlFor="pipeline-conflict-behavior"
                        className="mb-1 block font-medium text-zinc-800 dark:text-zinc-200"
                      >
                        Insert Conflict Behavior
                      </label>
                      <select
                        id="pipeline-conflict-behavior"
                        disabled={isArchived}
                        value={form.conflictBehavior}
                        onChange={(e) =>
                          setForm((prev) => ({
                            ...prev,
                            conflictBehavior: e.target
                              .value as InsertConflictBehavior,
                          }))
                        }
                        className="h-8 w-full max-w-xs rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                      >
                        <option value="fail">
                          Fail on unique key conflict
                        </option>
                        <option value="skip">
                          Skip duplicate unique key conflicts
                        </option>
                      </select>
                    </div>
                    <p className="text-[11px] text-amber-700 dark:text-amber-300">
                      Warning: Insert-only mode with full sync can insert
                      duplicate rows on repeated runs unless a destination unique
                      index enforces deduplication.
                    </p>
                  </div>
                )}
              </div>
            </div>
          )}

          {activeStep === 'review' && (
            <div className="space-y-5">
              <div className="grid grid-cols-1 gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/70 p-4 sm:grid-cols-2 lg:grid-cols-3 dark:border-zinc-800 dark:bg-zinc-950/50">
                <div>
                  <div className="text-[11px] text-zinc-500">Pipeline Name</div>
                  <div className="mt-0.5 font-semibold text-zinc-900 dark:text-zinc-100">
                    {form.name || 'Not set'}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-zinc-500">Source</div>
                  <div className="mt-0.5 font-mono text-zinc-900 dark:text-zinc-100">
                    {selectedSourceConn?.name ?? 'None'} ·{' '}
                    {form.sourceObjectKey || 'None'}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-zinc-500">Destination</div>
                  <div className="mt-0.5 font-mono text-zinc-900 dark:text-zinc-100">
                    {selectedDestConn?.name ?? 'None'} ·{' '}
                    {form.destinationObjectKey || 'None'}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-zinc-500">
                    Attached Mapping
                  </div>
                  <div className="mt-0.5 text-zinc-900 dark:text-zinc-100">
                    {selectedMapping
                      ? `${selectedMapping.name} (${selectedMapping.status})`
                      : 'None selected'}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-zinc-500">Sync Mode</div>
                  <div className="mt-0.5 text-zinc-900 dark:text-zinc-100">
                    {form.syncMode === 'incremental'
                      ? `Incremental (${form.cursorStrategy}: ${form.cursorFieldPath || 'unset'})`
                      : 'Full sync'}{' '}
                    · {form.batchSize} rows/batch
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-zinc-500">
                    Write Strategy
                  </div>
                  <div className="mt-0.5 text-zinc-900 dark:text-zinc-100">
                    {form.writeStrategy === 'upsert'
                      ? `Upsert (${form.conflictKeyFields.join(', ') || 'no keys'})`
                      : `Insert only (${form.conflictBehavior})`}
                  </div>
                </div>
              </div>

              <PipelineValidationPanel
                status={status}
                isEnabled={isEnabled}
                validationSummary={validationSummary}
                driftStatus={savedPipeline?.driftStatus}
                mappingId={form.mappingId || undefined}
                sourceConnectionId={form.sourceConnectionId || undefined}
                destinationConnectionId={
                  form.destinationConnectionId || undefined
                }
                isValidating={isValidating}
                onValidate={
                  savedPipeline && !isArchived ? handleSaveAndValidate : undefined
                }
              />
            </div>
          )}
        </CardContent>
      </Card>

      {/* Footer Navigation & Save Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-zinc-200/90 bg-white px-4 py-3 shadow-[0_1px_2px_rgba(15,23,42,0.04)] dark:border-zinc-800 dark:bg-zinc-900">
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={stepIndex <= 0}
            onClick={() => {
              const prev = STEPS[stepIndex - 1]
              if (prev) setActiveStep(prev.id)
            }}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Back</span>
          </Button>
          <Button
            variant="secondary"
            size="sm"
            disabled={stepIndex >= STEPS.length - 1}
            onClick={() => {
              const next = STEPS[stepIndex + 1]
              if (next) setActiveStep(next.id)
            }}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <span>Next</span>
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={isArchived || isSaving || isValidating}
            onClick={handleSaveAsDraft}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            {isSaving ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Save className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span>{isSaving ? 'Saving…' : 'Save as Draft'}</span>
          </Button>

          <Button
            variant="primary"
            size="sm"
            disabled={isArchived || isSaving || isValidating}
            onClick={handleSaveAndValidate}
          >
            {isValidating ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span>{isValidating ? 'Validating…' : 'Save & Validate'}</span>
          </Button>
        </div>
      </div>
    </div>
  )
}
