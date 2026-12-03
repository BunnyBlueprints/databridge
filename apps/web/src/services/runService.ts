import { buildApiUrl } from '../config/env.ts'
import type {
  CancelRunPayload,
  RecoverRunPayload,
  SyncCheckpointListResponse,
  SyncRunListResponse,
  SyncRunRecord,
  SyncRunReliabilityResponse,
  SyncRunStatus,
  TransformPresetDescriptor,
  TriggerRunPayload,
} from '../types/run.ts'
import {
  buildAuthenticatedFetchInit,
  isAbortError,
  isPlainRecord,
  normalizeApiErrorCode,
  notifyUnauthorizedIfNeeded,
  resolveTimeoutMs,
  sanitizeApiMessage,
} from './apiClientUtils.ts'

export const DEFAULT_RUN_REQUEST_TIMEOUT_MS = 20_000

export interface RunRequestOptions {
  timeoutMs?: number
  signal?: AbortSignal
  fetcher?: typeof fetch
}

export interface ListPipelineRunsParams {
  status?: SyncRunStatus
  limit?: number
  offset?: number
}

export class RunApiClientError extends Error {
  readonly status: number
  readonly errorCode: string
  readonly isAborted: boolean

  constructor(options: {
    status: number
    errorCode: string
    message: string
    isAborted?: boolean
  }) {
    super(options.message)
    this.name = 'RunApiClientError'
    this.status = options.status
    this.errorCode = options.errorCode
    this.isAborted = Boolean(options.isAborted)
  }
}

function mapStatusToDefaultCode(httpStatus: number): string {
  if (httpStatus === 404) return 'RUN_NOT_FOUND'
  if (httpStatus === 409) return 'PIPELINE_RUN_ALREADY_ACTIVE'
  if (httpStatus === 400 || httpStatus === 422) return 'INVALID_RUN_REQUEST'
  if (httpStatus === 502) return 'NETWORK_ERROR'
  if (httpStatus === 503) return 'DATABASE_UNAVAILABLE'
  if (httpStatus === 408 || httpStatus === 504) return 'TIMEOUT'
  return 'SERVER_ERROR'
}

function fallbackMessageForError(httpStatus: number, errorCode: string): string {
  if (errorCode === 'PIPELINE_RUN_ALREADY_ACTIVE') {
    return 'A sync run is already active for this pipeline. Wait for it to finish or cancel it first.'
  }
  if (errorCode === 'PIPELINE_NOT_READY') {
    return 'Pipeline must pass validation and be in Ready status before running.'
  }
  if (errorCode === 'PIPELINE_DISABLED') {
    return 'Pipeline is disabled. Enable it before starting an execution run.'
  }
  if (errorCode === 'ARCHIVED_PIPELINE') {
    return 'Archived pipelines cannot be executed.'
  }
  if (errorCode === 'PIPELINE_VALIDATION_FAILED') {
    return 'Pipeline failed current validation checks and must be fixed before executing.'
  }
  if (errorCode === 'PIPELINE_VERSION_CONFLICT') {
    return 'Pipeline configuration changed elsewhere. Reload the latest version before running.'
  }
  if (errorCode === 'INCREMENTAL_EXECUTION_UNSUPPORTED') {
    return 'Incremental execution is not supported and live-verified for one of the selected connectors.'
  }
  if (errorCode === 'CURSOR_CONFIGURATION_MISMATCH') {
    return 'Pipeline stream, cursor, or destination write settings changed since the last committed cursor. Reset the incremental cursor explicitly before running.'
  }
  if (errorCode === 'STALE_CURSOR_ADVANCEMENT') {
    return 'Incremental cursor advanced concurrently by another run; cursor commit was blocked cleanly.'
  }
  if (errorCode === 'UNSAFE_RECOVERY_REPLAY') {
    return 'Replay of this ambiguous batch is unsafe under the current non-idempotent write strategy. Reconcile the destination manually or abort.'
  }
  if (errorCode === 'RECOVERY_ALREADY_IN_PROGRESS') {
    return 'Another execution or recovery worker holds an active lease on this sync run.'
  }
  if (errorCode === 'STALE_RECOVERY_CLAIM') {
    return 'Recovery claim expired or was superseded by another worker.'
  }
  if (errorCode === 'AMBIGUOUS_WRITE_OUTCOME') {
    return 'Destination write acknowledgment was lost before commit verification. Inspect checkpoints and reliability status.'
  }
  if (errorCode === 'RECOVERY_NOT_ELIGIBLE') {
    return 'This sync run is not eligible for automatic or manual checkpoint resume.'
  }
  if (errorCode === 'CONNECTOR_EXECUTION_UNSUPPORTED') {
    return 'One of the connectors in this pipeline is not supported and verified for execution in this release.'
  }
  if (errorCode === 'RUN_ALREADY_TERMINAL') {
    return 'This sync run has already finished and can no longer be cancelled.'
  }
  if (errorCode === 'PIPELINE_NOT_FOUND') {
    return 'The requested pipeline could not be found.'
  }
  if (errorCode === 'RUN_NOT_FOUND' || httpStatus === 404) {
    return 'The requested sync run could not be found.'
  }
  if (errorCode === 'DATABASE_UNAVAILABLE' || httpStatus === 503) {
    return 'Execution persistence service is currently unavailable.'
  }
  if (errorCode === 'TIMEOUT' || httpStatus === 408 || httpStatus === 504) {
    return 'The execution request timed out before the server responded.'
  }
  return 'Unable to complete the sync run request.'
}

async function parseErrorAndThrow(response: Response): Promise<never> {
  const defaultCode = mapStatusToDefaultCode(response.status)
  let rawBody: unknown
  try {
    rawBody = await response.json()
  } catch {
    rawBody = null
  }

  const record = isPlainRecord(rawBody) ? rawBody : null
  const errorCode = normalizeApiErrorCode(
    record?.errorCode ?? record?.code,
    defaultCode,
  )
  const message = sanitizeApiMessage(
    record?.message ?? record?.error,
    fallbackMessageForError(response.status, errorCode),
  )

  throw new RunApiClientError({
    status: response.status,
    errorCode,
    message,
  })
}

export async function requestRunJson<T>(
  path: string,
  init: {
    method: 'GET' | 'POST' | 'PUT' | 'DELETE'
    bodyPayload?: unknown
  },
  options: RunRequestOptions = {},
): Promise<T> {
  const fetcher = options.fetcher ?? globalThis.fetch
  if (typeof fetcher !== 'function') {
    throw new RunApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message: 'Unable to reach the backend API service.',
    })
  }

  if (options.signal?.aborted) {
    throw new RunApiClientError({
      status: 0,
      errorCode: 'ABORTED',
      message: 'Request was cancelled.',
      isAborted: true,
    })
  }

  const timeoutMs = resolveTimeoutMs(
    options.timeoutMs,
    DEFAULT_RUN_REQUEST_TIMEOUT_MS,
  )
  const controller = new AbortController()
  let timedOut = false

  const timeoutId = globalThis.setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)

  const onExternalAbort = () => controller.abort()
  options.signal?.addEventListener('abort', onExternalAbort, { once: true })

  try {
    const headers: Record<string, string> = {
      Accept: 'application/json',
    }
    const fetchInit: RequestInit = {
      method: init.method,
      headers,
      signal: controller.signal,
    }
    if (init.bodyPayload !== undefined) {
      headers['Content-Type'] = 'application/json'
      fetchInit.body = JSON.stringify(init.bodyPayload)
    }

    const response = await fetcher(
      buildApiUrl(path),
      buildAuthenticatedFetchInit(fetchInit),
    )
    if (!response.ok) {
      notifyUnauthorizedIfNeeded(response.status, path)
      await parseErrorAndThrow(response)
    }

    try {
      return (await response.json()) as T
    } catch {
      throw new RunApiClientError({
        status: response.status,
        errorCode: 'SERVER_ERROR',
        message: 'Received an unexpected non-JSON response from execution API.',
      })
    }
  } catch (err) {
    if (err instanceof RunApiClientError) {
      throw err
    }
    if (isAbortError(err)) {
      if (timedOut && !options.signal?.aborted) {
        throw new RunApiClientError({
          status: 504,
          errorCode: 'TIMEOUT',
          message: 'Execution request timed out before the server responded.',
        })
      }
      throw new RunApiClientError({
        status: 0,
        errorCode: 'ABORTED',
        message: 'Request was cancelled.',
        isAborted: true,
      })
    }
    throw new RunApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message: 'Unable to reach the DataBridge execution API.',
    })
  } finally {
    globalThis.clearTimeout(timeoutId)
    options.signal?.removeEventListener('abort', onExternalAbort)
  }
}

export async function triggerPipelineRun(
  pipelineId: string,
  payload: TriggerRunPayload = {},
  options: RunRequestOptions = {},
): Promise<SyncRunRecord> {
  return requestRunJson<SyncRunRecord>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/runs`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function listPipelineRuns(
  pipelineId: string,
  params: ListPipelineRunsParams = {},
  options: RunRequestOptions = {},
): Promise<SyncRunListResponse> {
  const qs = new URLSearchParams()
  if (params.status) qs.set('status', params.status)
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<SyncRunListResponse>(
    `/api/v1/pipelines/${encodeURIComponent(pipelineId)}/runs${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function getSyncRun(
  runId: string,
  options: RunRequestOptions = {},
): Promise<SyncRunRecord> {
  return requestRunJson<SyncRunRecord>(
    `/api/v1/runs/${encodeURIComponent(runId)}`,
    { method: 'GET' },
    options,
  )
}

export async function cancelSyncRun(
  runId: string,
  payload: CancelRunPayload = {},
  options: RunRequestOptions = {},
): Promise<SyncRunRecord> {
  return requestRunJson<SyncRunRecord>(
    `/api/v1/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
}

export async function getSupportedTransformPresets(
  options: RunRequestOptions = {},
): Promise<TransformPresetDescriptor[]> {
  const res = await requestRunJson<{ items: TransformPresetDescriptor[] }>(
    '/api/v1/runs/transforms',
    { method: 'GET' },
    options,
  )
  return res.items
}

export async function listRunCheckpoints(
  runId: string,
  params: { limit?: number; offset?: number } = {},
  options: RunRequestOptions = {},
): Promise<SyncCheckpointListResponse> {
  const qs = new URLSearchParams()
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.offset !== undefined) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return requestRunJson<SyncCheckpointListResponse>(
    `/api/v1/runs/${encodeURIComponent(runId)}/checkpoints${suffix}`,
    { method: 'GET' },
    options,
  )
}

export async function getRunReliability(
  runId: string,
  options: RunRequestOptions = {},
): Promise<SyncRunReliabilityResponse> {
  return requestRunJson<SyncRunReliabilityResponse>(
    `/api/v1/runs/${encodeURIComponent(runId)}/reliability`,
    { method: 'GET' },
    options,
  )
}

export async function recoverSyncRun(
  runId: string,
  payload: RecoverRunPayload = { action: 'resume' },
  options: RunRequestOptions = {},
): Promise<SyncRunRecord> {
  return requestRunJson<SyncRunRecord>(
    `/api/v1/runs/${encodeURIComponent(runId)}/recover`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
}
