import type { ConnectorType } from './dashboard.ts'
import type {
  IncrementalCursorStrategy,
  PipelineSyncMode,
  PipelineWriteStrategy,
} from './pipeline.ts'

export type SyncRunStatus =
  | 'pending'
  | 'running'
  | 'retrying'
  | 'recovering'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'intervention_required'

export type SyncRunTriggerType = 'manual' | 'scheduled'

export type SyncRunErrorPhase =
  | 'plan'
  | 'extract'
  | 'transform'
  | 'write'
  | 'lifecycle'

export type CheckpointState =
  | 'pending'
  | 'processing'
  | 'committed'
  | 'failed'
  | 'retry_pending'
  | 'ambiguous'

export type WriteOutcome =
  | 'not_started'
  | 'in_flight'
  | 'committed'
  | 'rolled_back'
  | 'failed'
  | 'ambiguous'

export type RecoveryAction = 'resume' | 'abort'

export interface SyncRunCounters {
  rowsExtracted: number
  rowsTransformed: number
  rowsInserted: number
  rowsUpdated: number
  rowsSkipped: number
  rowsFailed: number
  batchesCompleted: number
}

export interface SyncRunErrorInfo {
  code: string
  message: string
  phase: SyncRunErrorPhase | null
}

export interface SyncRunRecord {
  id: string
  pipelineId: string
  pipelineName: string | null
  pipelineVersion: number
  mappingId: string
  mappingVersion: number
  triggerType: SyncRunTriggerType
  status: SyncRunStatus
  syncMode: PipelineSyncMode
  writeStrategy: PipelineWriteStrategy
  cursorStrategy?: IncrementalCursorStrategy | null
  cursorFieldPath?: string | null
  cursorBefore?: string | null
  cursorAfter?: string | null
  cursorAdvanced?: boolean
  sourceConnectionId: string
  sourceConnectorType: ConnectorType | null
  sourceObjectKey: string
  destinationConnectionId: string
  destinationConnectorType: ConnectorType | null
  destinationObjectKey: string
  executionSnapshot: Record<string, unknown>
  counters: SyncRunCounters
  durationMs: number | null
  error: SyncRunErrorInfo | null
  executionMetadata: Record<string, unknown>
  retryAttempt?: number
  maxRetries?: number
  nextRetryAt?: string | null
  lastRetryErrorCode?: string | null
  recoveryCount?: number
  resumedFromCheckpointSeq?: number | null
  lastResumedAt?: string | null
  idempotencyMode?: string | null
  interventionReason?: string | null
  extractDurationMs?: number | null
  transformDurationMs?: number | null
  writeDurationMs?: number | null
  retryBackoffDurationMs?: number | null
  recoveryDurationMs?: number | null
  attemptedBatches?: number
  retriedBatches?: number
  replayedBatches?: number
  scheduleId?: string | null
  scheduledJobId?: string | null
  scheduledFor?: string | null
  dispatchDelayMs?: number | null
  initiatedByUserId?: string | null
  initiatedByType?: 'user' | 'scheduler' | 'system' | null
  initiatedByEmail?: string | null
  cancelledByUserId?: string | null
  recoveredByUserId?: string | null
  recoveredByType?: 'user' | 'system' | null
  cancelRequestedAt: string | null
  startedAt: string | null
  finishedAt: string | null
  createdAt: string
  updatedAt: string
}

export interface SyncCheckpointRecord {
  id: string
  runId: string
  pipelineId: string
  sequenceNo: number
  idempotencyKey: string
  checkpointState: CheckpointState
  sourceBoundary: Record<string, unknown>
  snapshotFingerprint: string
  rowsExtracted: number
  rowsTransformed: number
  rowsInserted: number
  rowsUpdated: number
  rowsSkipped: number
  rowsFailed: number
  writeOutcome: WriteOutcome
  idempotencyStrategy: string
  retryCount: number
  errorCode: string | null
  errorMessage: string | null
  recoveryMetadata: Record<string, unknown>
  committedAt: string | null
  createdAt: string
  updatedAt: string
}

export interface SyncCheckpointListResponse {
  items: SyncCheckpointRecord[]
  total: number
  limit: number
  offset: number
}

export interface SyncCheckpointStateCounts {
  pending: number
  processing: number
  committed: number
  failed: number
  retryPending: number
  ambiguous: number
}

export interface SyncRunReliabilityResponse {
  runId: string
  pipelineId: string
  runStatus: SyncRunStatus
  idempotencyMode: string | null
  replaySafe: boolean
  canResume: boolean
  canAbort: boolean
  blockingReason: string | null
  retryAttempt: number
  maxRetries: number
  nextRetryAt: string | null
  lastRetryErrorCode: string | null
  recoveryCount: number
  activeRecoveryLease: boolean
  resumedFromCheckpointSeq: number | null
  lastResumedAt: string | null
  interventionReason: string | null
  checkpointCounts: SyncCheckpointStateCounts
}

export interface RecoverRunPayload {
  action?: RecoveryAction
  reason?: string
  actor?: string
  waitForCompletion?: boolean
}

export interface SyncRunListResponse {
  items: SyncRunRecord[]
  total: number
  limit: number
  offset: number
}

export interface TriggerRunPayload {
  expectedVersion?: number
  waitForCompletion?: boolean
}

export interface CancelRunPayload {
  reason?: string
}

export interface TransformPresetDescriptor {
  presetName: string
  description: string
  acceptedParams: string[]
}

export interface TransformCatalogResponse {
  items: TransformPresetDescriptor[]
}
