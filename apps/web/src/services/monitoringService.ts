import type { ConnectorType } from '../types/dashboard.ts'
import type {
  ExecutionLogSeverity,
  GlobalMonitoringMetricsResponse,
  LogRetentionCleanupRequest,
  LogRetentionCleanupResponse,
  PipelineMetricsResponse,
  RunSortField,
  SortOrder,
  SyncExecutionLogListResponse,
  SyncRunDetailResponse,
  SyncRunMetricsResponse,
} from '../types/monitoring.ts'
import type { PipelineSyncMode } from '../types/pipeline.ts'
import type {
  SyncRunListResponse,
  SyncRunStatus,
  SyncRunTriggerType,
} from '../types/run.ts'
import { requestRunJson, type RunRequestOptions } from './runService.ts'

export interface ListGlobalRunsParams {
  pipelineId?: string
  status?: SyncRunStatus
  connectorType?: ConnectorType
  syncMode?: PipelineSyncMode
  triggerType?: SyncRunTriggerType
  startAt?: string
  endAt?: string
  q?: string
  sortBy?: RunSortField
  sortOrder?: SortOrder
  limit?: number
  offset?: number
}

export interface ListRunLogsParams {
  severity?: ExecutionLogSeverity
  eventCode?: string
  startAt?: string
  endAt?: string
  q?: string
  limit?: number
  offset?: number
}

export async function listGlobalRuns(
  params: ListGlobalRunsParams = {},
  options: RunRequestOptions = {},
): Promise<SyncRunListResponse> {
  const qs = new URLSearchParams()
  if (params.pipelineId) qs.set('pipelineId', params.pipelineId)
  if (params.status) qs.set('status', params.status)
  if (params.connectorType) qs.set('connectorType', params.connectorType)
  if (params.syncMode) qs.set('syncMode', params.syncMode)
  if (params.triggerType) qs.set('triggerType', params.triggerType)
  if (params.startAt) qs.set('startAt', params.startAt)
  if (params.endAt) qs.set('endAt', params.endAt)
  if (params.q?.trim()) qs.set('q', params.q.trim())
  if (params.sortBy) qs.set('sortBy', params.sortBy)
  if (params.sortOrder) qs.set('sortOrder', params.sortOrder)
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<SyncRunListResponse>(
    `/api/v1/runs${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function getRunDetail(
  runId: string,
  options: RunRequestOptions = {},
): Promise<SyncRunDetailResponse> {
  return requestRunJson<SyncRunDetailResponse>(
    `/api/v1/runs/${encodeURIComponent(runId)}/detail`,
    { method: 'GET' },
    options,
  )
}

export async function getRunMetrics(
  runId: string,
  options: RunRequestOptions = {},
): Promise<SyncRunMetricsResponse> {
  return requestRunJson<SyncRunMetricsResponse>(
    `/api/v1/runs/${encodeURIComponent(runId)}/metrics`,
    { method: 'GET' },
    options,
  )
}

export async function listRunLogs(
  runId: string,
  params: ListRunLogsParams = {},
  options: RunRequestOptions = {},
): Promise<SyncExecutionLogListResponse> {
  const qs = new URLSearchParams()
  if (params.severity) qs.set('severity', params.severity)
  if (params.eventCode?.trim()) qs.set('eventCode', params.eventCode.trim())
  if (params.startAt) qs.set('startAt', params.startAt)
  if (params.endAt) qs.set('endAt', params.endAt)
  if (params.q?.trim()) qs.set('q', params.q.trim())
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<SyncExecutionLogListResponse>(
    `/api/v1/runs/${encodeURIComponent(runId)}/logs${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function getPipelineMetrics(
  pipelineId: string,
  windowHours: number = 168,
  options: RunRequestOptions = {},
): Promise<PipelineMetricsResponse> {
  const qs = new URLSearchParams({ windowHours: String(windowHours) })
  return requestRunJson<PipelineMetricsResponse>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/metrics?${qs.toString()}`,
    { method: 'GET' },
    options,
  )
}

export async function getGlobalMonitoringMetrics(
  params: {
    windowHours?: number
    pipelineId?: string
    connectorType?: ConnectorType
    syncMode?: PipelineSyncMode
    triggerType?: SyncRunTriggerType
  } = {},
  options: RunRequestOptions = {},
): Promise<GlobalMonitoringMetricsResponse> {
  const qs = new URLSearchParams()
  if (params.windowHours !== undefined) {
    qs.set('windowHours', String(params.windowHours))
  }
  if (params.pipelineId) qs.set('pipelineId', params.pipelineId)
  if (params.connectorType) qs.set('connectorType', params.connectorType)
  if (params.syncMode) qs.set('syncMode', params.syncMode)
  if (params.triggerType) qs.set('triggerType', params.triggerType)
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<GlobalMonitoringMetricsResponse>(
    `/api/v1/monitoring/metrics${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function cleanupExecutionLogs(
  payload: LogRetentionCleanupRequest = {},
  options: RunRequestOptions = {},
): Promise<LogRetentionCleanupResponse> {
  return requestRunJson<LogRetentionCleanupResponse>(
    '/api/v1/monitoring/logs/retention',
    { method: 'POST', bodyPayload: payload },
    options,
  )
}
