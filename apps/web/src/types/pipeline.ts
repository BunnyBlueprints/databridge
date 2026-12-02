import type { ConnectionStatus } from './connection.ts'
import type { ConnectorType } from './dashboard.ts'
import type { MappingStatus, ScalarJsonValue } from './mapping.ts'
import type { SchemaObjectType } from './schema.ts'

export type PipelineSyncMode = 'full' | 'incremental'

export type PipelineWriteStrategy = 'insert_only' | 'upsert'

export type PipelineStatus =
  | 'draft'
  | 'ready'
  | 'invalid'
  | 'disabled'
  | 'archived'

export type IncrementalCursorStrategy = 'timestamp' | 'monotonic_id'

export type InsertConflictBehavior = 'fail' | 'skip'

export type PipelineIssueSeverity = 'error' | 'warning'

export interface PipelineSyncConfig {
  batchSize: number
  batchTimeoutSeconds: number
  maxRetries: number
  cursorFieldPath?: string | null
  cursorStrategy?: IncrementalCursorStrategy | null
  lookbackWindowSeconds: number
  initialCursorValue?: ScalarJsonValue
}

export interface PipelineWriteConfig {
  conflictKeyFields: string[]
  conflictBehavior: InsertConflictBehavior
  commitPerBatch: boolean
}

export interface PipelineValidationIssue {
  severity: PipelineIssueSeverity
  code: string
  message: string
  fieldPath?: string | null
}

export interface PipelineValidationSummary {
  isValid: boolean
  errorCount: number
  warningCount: number
  issues: PipelineValidationIssue[]
  validatedAt: string
}

export interface PipelineConnectionSummary {
  id: string
  name: string
  connectorType: ConnectorType
  status: ConnectionStatus
}

export interface PipelineMappingSummary {
  id: string
  name: string
  status: MappingStatus
  mappingVersion: number
  sourceObjectKey: string
  destinationObjectKey: string
  sourceSchemaFingerprint: string | null
  destinationSchemaFingerprint: string | null
  ruleCount: number
}

export interface PipelineDriftStatus {
  hasSchemaDrift: boolean
  sourceDriftDetected: boolean
  destinationDriftDetected: boolean
  mappingVersionChanged: boolean
  requiresRevalidation: boolean
  currentSourceFingerprint: string | null
  currentDestinationFingerprint: string | null
}

export interface PipelineCursorSummary {
  hasCursorState: boolean
  cursorFieldPath: string
  cursorStrategy: IncrementalCursorStrategy
  cursorCanonicalType: string | null
  lastCommittedCursor: string | null
  cursorConfigMatchesPipeline: boolean
  pipelineVersion: number
  stateVersion: number
  lastRunId: string | null
  resetCount: number
  lastResetAt: string | null
  lastCommittedAt: string | null
  updatedAt: string | null
}

export interface PipelineCursorStateResponse {
  pipelineId: string
  syncMode: PipelineSyncMode
  cursorConfigFingerprint: string | null
  cursorState: PipelineCursorSummary | null
}

export interface ResetCursorPayload {
  expectedVersion?: number
  reason?: string
}

export interface PipelineRecord {
  id: string
  name: string
  description: string | null
  sourceConnectionId: string
  sourceObjectKey: string
  destinationConnectionId: string
  destinationObjectKey: string
  mappingId: string
  syncMode: PipelineSyncMode
  syncConfig: PipelineSyncConfig
  writeStrategy: PipelineWriteStrategy
  writeConfig: PipelineWriteConfig
  status: PipelineStatus
  isEnabled: boolean
  pipelineVersion: number
  lastValidatedMappingVersion: number | null
  lastValidatedSourceFingerprint: string | null
  lastValidatedDestinationFingerprint: string | null
  validationSummary: PipelineValidationSummary | null
  archivedAt: string | null
  createdAt: string
  updatedAt: string
  sourceConnection: PipelineConnectionSummary | null
  destinationConnection: PipelineConnectionSummary | null
  mapping: PipelineMappingSummary | null
  driftStatus: PipelineDriftStatus | null
  cursorState?: PipelineCursorSummary | null
}

export interface PipelineListResponse {
  items: PipelineRecord[]
  total: number
  limit: number
  offset: number
}

export interface PipelineValidationResponse {
  pipelineId: string
  pipelineVersion: number
  status: PipelineStatus
  validationSummary: PipelineValidationSummary
}

export interface ConnectorCapability {
  connectorType: ConnectorType
  canDiscoverSchemas: boolean
  canExtractData: boolean
  canWriteData: boolean
  supportsInsertOnly: boolean
  supportsUpsert: boolean
  supportsReplaceDataset: boolean
  supportsIncrementalTimestamp: boolean
  supportsIncrementalMonotonicId: boolean
  supportsConflictKeys: boolean
  supportsTransactionalWrites: boolean
  supportedObjectTypesForWrite: SchemaObjectType[]
  executionImplemented: boolean
  incrementalExecutionImplemented?: boolean
  restrictions: string[]
}

export interface ConnectorCapabilityListResponse {
  items: ConnectorCapability[]
}

export interface ListPipelinesParams {
  sourceConnectionId?: string
  destinationConnectionId?: string
  mappingId?: string
  status?: PipelineStatus
  isEnabled?: boolean
  includeArchived?: boolean
  q?: string
  limit?: number
  offset?: number
}

export interface CreatePipelinePayload {
  name: string
  description?: string | null
  sourceConnectionId: string
  sourceObjectKey: string
  destinationConnectionId: string
  destinationObjectKey: string
  mappingId: string
  syncMode: PipelineSyncMode
  syncConfig: PipelineSyncConfig
  writeStrategy: PipelineWriteStrategy
  writeConfig: PipelineWriteConfig
}

export interface UpdatePipelinePayload {
  name?: string
  description?: string | null
  sourceConnectionId?: string
  sourceObjectKey?: string
  destinationConnectionId?: string
  destinationObjectKey?: string
  mappingId?: string
  syncMode?: PipelineSyncMode
  syncConfig?: PipelineSyncConfig
  writeStrategy?: PipelineWriteStrategy
  writeConfig?: PipelineWriteConfig
  expectedVersion?: number
}
