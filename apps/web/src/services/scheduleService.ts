import type {
  PipelineScheduleListResponse,
  PipelineScheduleRecord,
  PipelineScheduleUpsertPayload,
  ScheduleDeleteResponse,
  ScheduledExecutionJobListResponse,
  ScheduledJobStatus,
  SchedulePreviewPayload,
  SchedulePreviewResponse,
  SchedulerHealthResponse,
  ScheduleType,
} from '../types/schedule.ts'
import { requestRunJson, type RunRequestOptions } from './runService.ts'

export async function previewSchedule(
  payload: SchedulePreviewPayload,
  options: RunRequestOptions = {},
): Promise<SchedulePreviewResponse> {
  return requestRunJson<SchedulePreviewResponse>(
    '/api/v1/schedules/preview',
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function getPipelineSchedule(
  pipelineId: string,
  options: RunRequestOptions = {},
): Promise<PipelineScheduleRecord> {
  return requestRunJson<PipelineScheduleRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule`,
    { method: 'GET' },
    options,
  )
}

export async function createPipelineSchedule(
  pipelineId: string,
  payload: PipelineScheduleUpsertPayload,
  options: RunRequestOptions = {},
): Promise<PipelineScheduleRecord> {
  return requestRunJson<PipelineScheduleRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function updatePipelineSchedule(
  pipelineId: string,
  payload: PipelineScheduleUpsertPayload,
  options: RunRequestOptions = {},
): Promise<PipelineScheduleRecord> {
  return requestRunJson<PipelineScheduleRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule`,
    { method: 'PUT', bodyPayload: payload },
    options,
  )
}

export async function deletePipelineSchedule(
  pipelineId: string,
  options: RunRequestOptions = {},
): Promise<ScheduleDeleteResponse> {
  return requestRunJson<ScheduleDeleteResponse>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule`,
    { method: 'DELETE' },
    options,
  )
}

export async function enablePipelineSchedule(
  pipelineId: string,
  expectedVersion?: number,
  options: RunRequestOptions = {},
): Promise<PipelineScheduleRecord> {
  return requestRunJson<PipelineScheduleRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule/enable`,
    {
      method: 'POST',
      bodyPayload: expectedVersion !== undefined ? { expectedVersion } : {},
    },
    options,
  )
}

export async function disablePipelineSchedule(
  pipelineId: string,
  expectedVersion?: number,
  options: RunRequestOptions = {},
): Promise<PipelineScheduleRecord> {
  return requestRunJson<PipelineScheduleRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule/disable`,
    {
      method: 'POST',
      bodyPayload: expectedVersion !== undefined ? { expectedVersion } : {},
    },
    options,
  )
}

export async function listPipelineScheduleHistory(
  pipelineId: string,
  params: {
    jobStatus?: ScheduledJobStatus
    limit?: number
    offset?: number
  } = {},
  options: RunRequestOptions = {},
): Promise<ScheduledExecutionJobListResponse> {
  const qs = new URLSearchParams()
  if (params.jobStatus) qs.set('jobStatus', params.jobStatus)
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<ScheduledExecutionJobListResponse>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/schedule/history${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function listSchedules(
  params: {
    isEnabled?: boolean
    scheduleType?: ScheduleType
    pipelineId?: string
    q?: string
    limit?: number
    offset?: number
  } = {},
  options: RunRequestOptions = {},
): Promise<PipelineScheduleListResponse> {
  const qs = new URLSearchParams()
  if (typeof params.isEnabled === 'boolean') {
    qs.set('isEnabled', String(params.isEnabled))
  }
  if (params.scheduleType) qs.set('scheduleType', params.scheduleType)
  if (params.pipelineId) qs.set('pipelineId', params.pipelineId)
  if (params.q?.trim()) qs.set('q', params.q.trim())
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<PipelineScheduleListResponse>(
    `/api/v1/schedules${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function getSchedulerStatus(
  options: RunRequestOptions = {},
): Promise<SchedulerHealthResponse> {
  return requestRunJson<SchedulerHealthResponse>(
    '/api/v1/scheduler/status',
    { method: 'GET' },
    options,
  )
}

export async function listSchedulerJobs(
  params: {
    pipelineId?: string
    scheduleId?: string
    jobStatus?: ScheduledJobStatus
    limit?: number
    offset?: number
  } = {},
  options: RunRequestOptions = {},
): Promise<ScheduledExecutionJobListResponse> {
  const qs = new URLSearchParams()
  if (params.pipelineId) qs.set('pipelineId', params.pipelineId)
  if (params.scheduleId) qs.set('scheduleId', params.scheduleId)
  if (params.jobStatus) qs.set('jobStatus', params.jobStatus)
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<ScheduledExecutionJobListResponse>(
    `/api/v1/scheduler/jobs${suffix}`,
    { method: 'GET' },
    options,
  )
}
