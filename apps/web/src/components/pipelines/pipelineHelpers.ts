import type { ConnectorType } from '../../types/dashboard.ts'
import type { MappingRecord } from '../../types/mapping.ts'
import type {
  ConnectorCapability,
  CreatePipelinePayload,
  IncrementalCursorStrategy,
  InsertConflictBehavior,
  PipelineRecord,
  PipelineStatus,
  PipelineSyncMode,
  PipelineWriteStrategy,
  UpdatePipelinePayload,
} from '../../types/pipeline.ts'
import type { SchemaField } from '../../types/schema.ts'
import type { BadgeTone } from '../ui/Badge.tsx'

export interface PipelineEditorFormState {
  name: string
  description: string
  sourceConnectionId: string
  sourceObjectKey: string
  destinationConnectionId: string
  destinationObjectKey: string
  mappingId: string
  syncMode: PipelineSyncMode
  batchSize: number
  batchTimeoutSeconds: number
  maxRetries: number
  cursorFieldPath: string
  cursorStrategy: IncrementalCursorStrategy
  lookbackWindowSeconds: number
  initialCursorValue: string
  writeStrategy: PipelineWriteStrategy
  conflictKeyFields: string[]
  conflictBehavior: InsertConflictBehavior
  commitPerBatch: boolean
}

export const DEFAULT_PIPELINE_FORM_STATE: PipelineEditorFormState = {
  name: '',
  description: '',
  sourceConnectionId: '',
  sourceObjectKey: '',
  destinationConnectionId: '',
  destinationObjectKey: '',
  mappingId: '',
  syncMode: 'full',
  batchSize: 500,
  batchTimeoutSeconds: 30,
  maxRetries: 0,
  cursorFieldPath: '',
  cursorStrategy: 'timestamp',
  lookbackWindowSeconds: 0,
  initialCursorValue: '',
  writeStrategy: 'upsert',
  conflictKeyFields: [],
  conflictBehavior: 'fail',
  commitPerBatch: true,
}

export function pipelineRecordToFormState(
  record: PipelineRecord | null,
): PipelineEditorFormState {
  if (!record) {
    return { ...DEFAULT_PIPELINE_FORM_STATE }
  }
  const initialCursorRaw = record.syncConfig.initialCursorValue
  return {
    name: record.name,
    description: record.description ?? '',
    sourceConnectionId: record.sourceConnectionId,
    sourceObjectKey: record.sourceObjectKey,
    destinationConnectionId: record.destinationConnectionId,
    destinationObjectKey: record.destinationObjectKey,
    mappingId: record.mappingId,
    syncMode: record.syncMode,
    batchSize: record.syncConfig.batchSize,
    batchTimeoutSeconds: record.syncConfig.batchTimeoutSeconds,
    maxRetries: record.syncConfig.maxRetries,
    cursorFieldPath: record.syncConfig.cursorFieldPath ?? '',
    cursorStrategy: record.syncConfig.cursorStrategy ?? 'timestamp',
    lookbackWindowSeconds: record.syncConfig.lookbackWindowSeconds,
    initialCursorValue:
      initialCursorRaw === null || initialCursorRaw === undefined
        ? ''
        : String(initialCursorRaw),
    writeStrategy: record.writeStrategy,
    conflictKeyFields: [...record.writeConfig.conflictKeyFields],
    conflictBehavior: record.writeConfig.conflictBehavior,
    commitPerBatch: record.writeConfig.commitPerBatch,
  }
}

function parseInitialCursorForPayload(
  form: PipelineEditorFormState,
): string | number | null {
  if (form.syncMode !== 'incremental') return null
  const trimmed = form.initialCursorValue.trim()
  if (!trimmed) return null
  if (form.cursorStrategy === 'monotonic_id') {
    const parsed = Number(trimmed)
    return Number.isFinite(parsed) ? parsed : trimmed
  }
  return trimmed
}

export function buildCreatePipelinePayload(
  form: PipelineEditorFormState,
): CreatePipelinePayload {
  const trimmedDesc = form.description.trim()
  return {
    name: form.name.trim(),
    description: trimmedDesc ? trimmedDesc : null,
    sourceConnectionId: form.sourceConnectionId,
    sourceObjectKey: form.sourceObjectKey,
    destinationConnectionId: form.destinationConnectionId,
    destinationObjectKey: form.destinationObjectKey,
    mappingId: form.mappingId,
    syncMode: form.syncMode,
    syncConfig:
      form.syncMode === 'incremental'
        ? {
            batchSize: Number(form.batchSize) || 500,
            batchTimeoutSeconds: Number(form.batchTimeoutSeconds) || 30,
            maxRetries: Number(form.maxRetries) || 0,
            cursorFieldPath: form.cursorFieldPath.trim() || null,
            cursorStrategy: form.cursorStrategy,
            lookbackWindowSeconds: Number(form.lookbackWindowSeconds) || 0,
            initialCursorValue: parseInitialCursorForPayload(form),
          }
        : {
            batchSize: Number(form.batchSize) || 500,
            batchTimeoutSeconds: Number(form.batchTimeoutSeconds) || 30,
            maxRetries: Number(form.maxRetries) || 0,
            cursorFieldPath: null,
            cursorStrategy: null,
            lookbackWindowSeconds: 0,
            initialCursorValue: null,
          },
    writeStrategy: form.writeStrategy,
    writeConfig:
      form.writeStrategy === 'upsert'
        ? {
            conflictKeyFields: [...form.conflictKeyFields],
            conflictBehavior: form.conflictBehavior,
            commitPerBatch: form.commitPerBatch,
          }
        : {
            conflictKeyFields: [],
            conflictBehavior: form.conflictBehavior,
            commitPerBatch: form.commitPerBatch,
          },
  }
}

export function buildPartialPipelineUpdatePayload(
  saved: PipelineRecord,
  form: PipelineEditorFormState,
): UpdatePipelinePayload {
  const full = buildCreatePipelinePayload(form)
  const payload: UpdatePipelinePayload = {
    expectedVersion: saved.pipelineVersion,
  }

  if (full.name !== saved.name) {
    payload.name = full.name
  }
  if ((full.description ?? null) !== (saved.description ?? null)) {
    payload.description = full.description ?? null
  }
  if (full.sourceConnectionId !== saved.sourceConnectionId) {
    payload.sourceConnectionId = full.sourceConnectionId
  }
  if (full.sourceObjectKey !== saved.sourceObjectKey) {
    payload.sourceObjectKey = full.sourceObjectKey
  }
  if (full.destinationConnectionId !== saved.destinationConnectionId) {
    payload.destinationConnectionId = full.destinationConnectionId
  }
  if (full.destinationObjectKey !== saved.destinationObjectKey) {
    payload.destinationObjectKey = full.destinationObjectKey
  }
  if (full.mappingId !== saved.mappingId) {
    payload.mappingId = full.mappingId
  }
  if (full.syncMode !== saved.syncMode) {
    payload.syncMode = full.syncMode
  }
  if (full.writeStrategy !== saved.writeStrategy) {
    payload.writeStrategy = full.writeStrategy
  }

  const savedSyncNormalized = JSON.stringify({
    batchSize: saved.syncConfig.batchSize,
    batchTimeoutSeconds: saved.syncConfig.batchTimeoutSeconds,
    maxRetries: saved.syncConfig.maxRetries,
    cursorFieldPath: saved.syncConfig.cursorFieldPath ?? null,
    cursorStrategy: saved.syncConfig.cursorStrategy ?? null,
    lookbackWindowSeconds: saved.syncConfig.lookbackWindowSeconds,
    initialCursorValue: saved.syncConfig.initialCursorValue ?? null,
  })
  const nextSyncNormalized = JSON.stringify(full.syncConfig)
  if (savedSyncNormalized !== nextSyncNormalized) {
    payload.syncConfig = full.syncConfig
  }

  const savedWriteNormalized = JSON.stringify({
    conflictKeyFields: saved.writeConfig.conflictKeyFields,
    conflictBehavior: saved.writeConfig.conflictBehavior,
    commitPerBatch: saved.writeConfig.commitPerBatch,
  })
  const nextWriteNormalized = JSON.stringify(full.writeConfig)
  if (savedWriteNormalized !== nextWriteNormalized) {
    payload.writeConfig = full.writeConfig
  }

  return payload
}

export function filterMappingsForPipeline(
  mappings: readonly MappingRecord[],
  selection: Pick<
    PipelineEditorFormState,
    | 'sourceConnectionId'
    | 'sourceObjectKey'
    | 'destinationConnectionId'
    | 'destinationObjectKey'
  >,
): MappingRecord[] {
  if (
    !selection.sourceConnectionId ||
    !selection.sourceObjectKey ||
    !selection.destinationConnectionId ||
    !selection.destinationObjectKey
  ) {
    return []
  }
  return mappings.filter(
    (m) =>
      m.sourceConnectionId === selection.sourceConnectionId &&
      m.sourceObjectKey === selection.sourceObjectKey &&
      m.destinationConnectionId === selection.destinationConnectionId &&
      m.destinationObjectKey === selection.destinationObjectKey,
  )
}

export function getEligibleCursorFields(
  fields: readonly SchemaField[],
  strategy: IncrementalCursorStrategy,
): SchemaField[] {
  const allowed =
    strategy === 'timestamp'
      ? new Set(['datetime', 'date'])
      : new Set(['integer', 'number'])
  return fields.filter((f) => allowed.has(f.canonicalType))
}

export function getEligibleConflictKeyFields(
  fields: readonly SchemaField[],
  connectorType?: ConnectorType,
): SchemaField[] {
  return fields.filter(
    (f) =>
      f.primaryKey ||
      f.uniqueKey ||
      (connectorType === 'MongoDB' && f.fieldPath === '_id'),
  )
}

export function getPipelineStatusDisplay(
  status: PipelineStatus,
  isEnabled: boolean,
): { label: string; tone: BadgeTone; dot: boolean } {
  if (status === 'archived') {
    return { label: 'Archived', tone: 'zinc', dot: false }
  }
  if (!isEnabled || status === 'disabled') {
    return { label: 'Disabled', tone: 'amber', dot: true }
  }
  switch (status) {
    case 'ready':
      return { label: 'Ready', tone: 'emerald', dot: true }
    case 'invalid':
      return { label: 'Invalid', tone: 'rose', dot: true }
    default:
      return { label: 'Draft', tone: 'slate', dot: true }
  }
}

export function validatePipelineFormBeforeSubmit(
  form: PipelineEditorFormState,
  capabilitiesByType?: ReadonlyMap<ConnectorType, ConnectorCapability>,
  sourceConnectorType?: ConnectorType,
  destinationConnectorType?: ConnectorType,
): string | null {
  if (!form.name.trim()) {
    return 'Pipeline name is required.'
  }
  if (form.name.trim().length > 120) {
    return 'Pipeline name must be 120 characters or fewer.'
  }
  if (!form.sourceConnectionId || !form.sourceObjectKey) {
    return 'Select both a source connection and a discovered source object.'
  }
  if (!form.destinationConnectionId || !form.destinationObjectKey) {
    return 'Select both a destination connection and a discovered destination object.'
  }
  if (
    form.sourceConnectionId === form.destinationConnectionId &&
    form.sourceObjectKey === form.destinationObjectKey
  ) {
    return 'Source and destination cannot target the exact same connection and object.'
  }
  if (!form.mappingId) {
    return 'Select an attached field mapping before saving.'
  }
  if (form.syncMode === 'incremental' && !form.cursorFieldPath.trim()) {
    return 'Incremental sync requires a cursor field path.'
  }
  if (
    form.syncMode === 'incremental' &&
    form.cursorStrategy === 'monotonic_id' &&
    form.lookbackWindowSeconds > 0
  ) {
    return 'Lookback window is only supported with timestamp cursor strategy.'
  }
  if (
    form.syncMode === 'incremental' &&
    form.cursorStrategy === 'monotonic_id' &&
    form.initialCursorValue.trim() &&
    !Number.isFinite(Number(form.initialCursorValue.trim()))
  ) {
    return 'Monotonic ID initial cursor value must be a valid finite number.'
  }
  if (
    form.writeStrategy === 'upsert' &&
    form.conflictKeyFields.length === 0
  ) {
    return 'Upsert write strategy requires at least one conflict key field.'
  }

  if (capabilitiesByType && sourceConnectorType) {
    const srcCap = capabilitiesByType.get(sourceConnectorType)
    if (srcCap && !srcCap.canExtractData) {
      return `${sourceConnectorType} sources cannot be used for persistent pipeline extraction.`
    }
  }
  if (capabilitiesByType && destinationConnectorType) {
    const dstCap = capabilitiesByType.get(destinationConnectorType)
    if (dstCap && !dstCap.canWriteData) {
      return `${destinationConnectorType} is not supported as a writable pipeline destination.`
    }
  }
  return null
}

export function formatPipelineTimestamp(
  value: string | null | undefined,
): string {
  if (!value) return 'Never'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return 'Invalid date'
  return new Intl.DateTimeFormat(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  }).format(date)
}
