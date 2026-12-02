import type { SyncRunStatus } from './run.ts'

export type ScheduleType = 'interval' | 'cron'
export type IntervalUnit = 'minutes' | 'hours' | 'days'
export type OverlapPolicy = 'skip_if_running'
export type MisfirePolicy = 'skip_missed' | 'run_once_if_missed'
export type ScheduledJobStatus =
  | 'pending'
  | 'claimed'
  | 'dispatched'
  | 'skipped'
  | 'failed'
  | 'cancelled'

export interface PipelineScheduleUpsertPayload {
  scheduleType: ScheduleType
  intervalValue?: number | null
  intervalUnit?: IntervalUnit | null
  cronExpression?: string | null
  timezone: string
  isEnabled: boolean
  startAt?: string | null
  overlapPolicy?: OverlapPolicy
  misfirePolicy: MisfirePolicy
  expectedVersion?: number
}

export interface SchedulePreviewPayload {
  scheduleType: ScheduleType
  intervalValue?: number | null
  intervalUnit?: IntervalUnit | null
  cronExpression?: string | null
  timezone: string
  startAt?: string | null
  count?: number
}

export interface SchedulePreviewOccurrence {
  scheduledForUtc: string
  scheduledForLocal: string
  timezone: string
}

export interface SchedulePreviewResponse {
  valid: boolean
  scheduleType: ScheduleType
  timezone: string
  summary: string
  occurrences: SchedulePreviewOccurrence[]
}

export interface PipelineScheduleRecord {
  id: string
  pipelineId: string
  pipelineName: string | null
  pipelineStatus: string | null
  pipelineIsEnabled: boolean | null
  scheduleType: ScheduleType
  intervalValue: number | null
  intervalUnit: IntervalUnit | null
  cronExpression: string | null
  timezone: string
  isEnabled: boolean
  startAt: string | null
  nextRunAt: string | null
  lastScheduledAt: string | null
  lastDispatchedAt: string | null
  lastJobId: string | null
  lastRunId: string | null
  lastJobStatus: ScheduledJobStatus | null
  lastRunStatus: SyncRunStatus | null
  overlapPolicy: OverlapPolicy
  misfirePolicy: MisfirePolicy
  missedOccurrenceCount: number
  skippedOccurrenceCount: number
  scheduleVersion: number
  description: string
  createdAt: string
  updatedAt: string
}

export interface PipelineScheduleListResponse {
  items: PipelineScheduleRecord[]
  total: number
  limit: number
  offset: number
}

export interface ScheduleDeleteResponse {
  deleted: boolean
  pipelineId: string
  scheduleId: string
}

export interface ScheduledExecutionJobRecord {
  id: string
  scheduleId: string | null
  pipelineId: string
  pipelineName: string | null
  scheduleVersion: number
  scheduledFor: string
  occurrenceKey: string
  jobStatus: ScheduledJobStatus
  syncRunId: string | null
  syncRunStatus: SyncRunStatus | null
  attemptCount: number
  reasonCode: string | null
  reasonMessage: string | null
  metadata: Record<string, unknown>
  dispatchedAt: string | null
  completedAt: string | null
  createdAt: string
  updatedAt: string
}

export interface ScheduledExecutionJobListResponse {
  items: ScheduledExecutionJobRecord[]
  total: number
  limit: number
  offset: number
}

export interface SchedulerHealthResponse {
  schedulerEnabled: boolean
  workerRunning: boolean
  databaseHealthy: boolean
  pollIntervalSeconds: number
  lastPollAt: string | null
  lastSuccessfulPollAt: string | null
  lastHeartbeatAt: string | null
  lastErrorCode: string | null
  lastErrorMessage: string | null
  enabledScheduleCount: number
  pendingJobCount: number
  claimedJobCount: number
  activeScheduledExecutionCount: number
  missedOccurrenceCount: number
  skippedOccurrenceCount: number
  maxConcurrentExecutions: number
  nextScheduledExecutionAt: string | null
}
