import type { ConnectorType } from './dashboard.ts'
import type { PipelineSyncMode } from './pipeline.ts'
import type {
  SyncCheckpointStateCounts,
  SyncRunRecord,
  SyncRunReliabilityResponse,
  SyncRunStatus,
} from './run.ts'

export type ExecutionLogSeverity = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR'

export type ExecutionLogPhase =
  | 'plan'
  | 'extract'
  | 'transform'
  | 'write'
  | 'checkpoint'
  | 'retry'
  | 'recovery'
  | 'cursor'
  | 'schedule'
  | 'lifecycle'

export type RunSortField = 'created_at' | 'started_at' | 'duration_ms'
export type SortOrder = 'asc' | 'desc'

export interface SyncExecutionLogRecord {
  id: string
  runId: string
  pipelineId: string
  sequenceNo: number
  severity: ExecutionLogSeverity
  eventCode: string
  phase: ExecutionLogPhase | null
  message: string
  context: Record<string, unknown>
  eventAt: string
  createdAt: string
}

export interface SyncExecutionLogListResponse {
  items: SyncExecutionLogRecord[]
  total: number
  limit: number
  offset: number
}

export interface RunTimingMetrics {
  queueWaitMs: number | null
  totalDurationMs: number | null
  extractDurationMs: number | null
  transformDurationMs: number | null
  writeDurationMs: number | null
  retryBackoffDurationMs: number | null
  recoveryDurationMs: number | null
}

export interface RunProcessingMetrics {
  rowsExtracted: number
  rowsTransformed: number
  rowsInserted: number
  rowsUpdated: number
  rowsSkipped: number
  rowsFailed: number
  rowsCommitted: number
  batchesCompleted: number
  attemptedBatches: number
  retriedBatches: number
  replayedBatches: number
}

export interface RunPerformanceMetrics {
  rowsPerSecond: number | null
  batchesPerSecond: number | null
  avgBatchDurationMs: number | null
}

export interface RunReliabilityMetricsSummary {
  retryAttempt: number
  maxRetries: number
  recoveryCount: number
  idempotencyMode: string | null
  replaySafe: boolean
  requiresIntervention: boolean
  checkpointCounts: SyncCheckpointStateCounts
}

export interface SyncRunMetricsResponse {
  runId: string
  pipelineId: string
  status: SyncRunStatus
  syncMode: PipelineSyncMode
  startedAt: string | null
  finishedAt: string | null
  timing: RunTimingMetrics
  processing: RunProcessingMetrics
  performance: RunPerformanceMetrics
  reliability: RunReliabilityMetricsSummary
}

export interface TimelineEventEntry {
  id: string
  sequenceNo: number
  timestamp: string
  source: 'run_lifecycle' | 'execution_log' | 'checkpoint'
  severity: ExecutionLogSeverity
  eventCode: string
  phase: ExecutionLogPhase | null
  title: string
  detail: string
  context: Record<string, unknown>
}

export interface SyncRunDetailResponse {
  run: SyncRunRecord
  metrics: SyncRunMetricsResponse
  reliability: SyncRunReliabilityResponse
  checkpointCounts: SyncCheckpointStateCounts
  timeline: TimelineEventEntry[]
}

export interface StatusCountBreakdown {
  total: number
  pending: number
  running: number
  retrying: number
  recovering: number
  completed: number
  failed: number
  cancelled: number
  interventionRequired: number
}

export interface MonitoringTrendBucket {
  bucketStart: string
  totalRuns: number
  completedRuns: number
  failedRuns: number
  cancelledRuns: number
  rowsProcessed: number
  avgDurationMs: number | null
}

export interface ConnectorMetricsBreakdown {
  sourceConnectorType: ConnectorType | null
  destinationConnectorType: ConnectorType | null
  totalRuns: number
  completedRuns: number
  failedRuns: number
  rowsProcessed: number
}

export interface PipelineMetricsResponse {
  pipelineId: string
  pipelineName: string
  windowHours: number
  statusCounts: StatusCountBreakdown
  successRatePercent: number | null
  failureRatePercent: number | null
  lastRunAt: string | null
  lastSuccessfulRunAt: string | null
  avgDurationMs: number | null
  p50DurationMs: number | null
  p95DurationMs: number | null
  totalRowsExtracted: number
  totalRowsCommitted: number
  totalRowsFailed: number
  rowsPerSecond: number | null
  totalRetryAttempts: number
  totalRecoveries: number
  recentTrend: MonitoringTrendBucket[]
}

export interface GlobalMonitoringMetricsResponse {
  windowHours: number
  statusCounts: StatusCountBreakdown
  successRatePercent: number | null
  failureRatePercent: number | null
  avgDurationMs: number | null
  p50DurationMs: number | null
  p95DurationMs: number | null
  totalRowsExtracted: number
  totalRowsCommitted: number
  totalRowsFailed: number
  rowsPerSecond: number | null
  totalRetryAttempts: number
  totalRecoveries: number
  scheduledRuns?: number
  manualRuns?: number
  avgDispatchDelayMs?: number | null
  recentTrend: MonitoringTrendBucket[]
  connectorBreakdown: ConnectorMetricsBreakdown[]
}

export interface LogRetentionCleanupRequest {
  retentionDays?: number
  dryRun?: boolean
  batchLimit?: number
}

export interface LogRetentionCleanupResponse {
  retentionDays: number
  cutoffTimestamp: string
  dryRun: boolean
  eligibleCount: number
  deletedCount: number
  activeRunsProtected: number
  batchLimit: number
}
