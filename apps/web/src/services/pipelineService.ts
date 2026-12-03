import { buildApiUrl } from '../config/env.ts'
import type {
  ConnectorCapability,
  ConnectorCapabilityListResponse,
  CreatePipelinePayload,
  ListPipelinesParams,
  PipelineCursorStateResponse,
  PipelineListResponse,
  PipelineRecord,
  PipelineValidationResponse,
  ResetCursorPayload,
  UpdatePipelinePayload,
} from '../types/pipeline.ts'
import {
  buildAuthenticatedFetchInit,
  isAbortError,
  isPlainRecord,
  normalizeApiErrorCode,
  notifyUnauthorizedIfNeeded,
  resolveTimeoutMs,
  sanitizeApiMessage,
} from './apiClientUtils.ts'

export const DEFAULT_PIPELINE_REQUEST_TIMEOUT_MS = 15_000

const PIPELINES_ENDPOINT = '/api/v1/pipelines'

export interface PipelineRequestOptions {
  timeoutMs?: number
  signal?: AbortSignal
  fetcher?: typeof fetch
}

export class PipelineApiClientError extends Error {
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
    this.name = 'PipelineApiClientError'
    this.status = options.status
    this.errorCode = options.errorCode
    this.isAborted = Boolean(options.isAborted)
  }
}

function mapStatusToDefaultCode(httpStatus: number): string {
  if (httpStatus === 404) return 'PIPELINE_NOT_FOUND'
  if (httpStatus === 409) return 'PIPELINE_VERSION_CONFLICT'
  if (httpStatus === 400 || httpStatus === 422) return 'INVALID_PIPELINE_CONFIG'
  if (httpStatus === 502) return 'NETWORK_ERROR'
  if (httpStatus === 503) return 'DATABASE_UNAVAILABLE'
  if (httpStatus === 408 || httpStatus === 504) return 'TIMEOUT'
  return 'SERVER_ERROR'
}

function fallbackMessageForError(httpStatus: number, errorCode: string): string {
  if (errorCode === 'PIPELINE_NOT_FOUND' || httpStatus === 404) {
    return 'The requested pipeline could not be found.'
  }
  if (errorCode === 'CONNECTION_NOT_FOUND') {
    return 'One of the referenced connections could not be found.'
  }
  if (errorCode === 'MAPPING_NOT_FOUND') {
    return 'The referenced mapping could not be found.'
  }
  if (errorCode === 'PIPELINE_VERSION_CONFLICT') {
    return 'This pipeline was updated elsewhere. Reload the latest version before saving or changing state.'
  }
  if (errorCode === 'ARCHIVED_PIPELINE') {
    return 'Archived pipelines are immutable and cannot be modified, enabled, or validated.'
  }
  if (errorCode === 'DUPLICATE_PIPELINE') {
    return 'A pipeline with this name already exists.'
  }
  if (errorCode === 'MAPPING_PIPELINE_MISMATCH') {
    return 'The selected mapping connections or object keys do not match this pipeline.'
  }
  if (errorCode === 'DATABASE_UNAVAILABLE' || httpStatus === 503) {
    return 'Pipeline persistence service is currently unavailable.'
  }
  if (errorCode === 'TIMEOUT' || httpStatus === 408 || httpStatus === 504) {
    return 'The pipeline request timed out before the server responded.'
  }
  return 'Unable to complete the pipeline request. Check your configuration and try again.'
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

  throw new PipelineApiClientError({
    status: response.status,
    errorCode,
    message,
  })
}

async function requestPipelineJson<T>(
  path: string,
  init: {
    method: 'GET' | 'POST' | 'PUT' | 'DELETE'
    bodyPayload?: unknown
  },
  options: PipelineRequestOptions = {},
): Promise<T> {
  const fetcher = options.fetcher ?? globalThis.fetch
  if (typeof fetcher !== 'function') {
    throw new PipelineApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message: 'Unable to reach the backend API service.',
    })
  }

  if (options.signal?.aborted) {
    throw new PipelineApiClientError({
      status: 0,
      errorCode: 'ABORTED',
      message: 'Request was cancelled.',
      isAborted: true,
    })
  }

  const timeoutMs = resolveTimeoutMs(
    options.timeoutMs,
    DEFAULT_PIPELINE_REQUEST_TIMEOUT_MS,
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

    if (response.status === 204) {
      return undefined as T
    }

    try {
      return (await response.json()) as T
    } catch (jsonError) {
      if (timedOut || isAbortError(jsonError)) {
        throw jsonError
      }
      throw new PipelineApiClientError({
        status: response.status,
        errorCode: 'SERVER_ERROR',
        message: 'Received an invalid JSON response from the backend API.',
      })
    }
  } catch (error) {
    if (error instanceof PipelineApiClientError) {
      throw error
    }
    if (timedOut) {
      throw new PipelineApiClientError({
        status: 504,
        errorCode: 'TIMEOUT',
        message: 'The pipeline request timed out before the server responded.',
      })
    }
    if (isAbortError(error)) {
      throw new PipelineApiClientError({
        status: 0,
        errorCode: 'ABORTED',
        message: 'Request was cancelled.',
        isAborted: true,
      })
    }
    throw new PipelineApiClientError({
      status: 0,
      errorCode: 'NETWORK_ERROR',
      message:
        'Unable to reach the backend API. Check that the server is running and try again.',
    })
  } finally {
    globalThis.clearTimeout(timeoutId)
    options.signal?.removeEventListener('abort', onExternalAbort)
  }
}

function assertValidPipelineRecord(raw: unknown): PipelineRecord {
  if (
    !isPlainRecord(raw) ||
    typeof raw.id !== 'string' ||
    typeof raw.name !== 'string' ||
    typeof raw.sourceConnectionId !== 'string' ||
    typeof raw.sourceObjectKey !== 'string' ||
    typeof raw.destinationConnectionId !== 'string' ||
    typeof raw.destinationObjectKey !== 'string' ||
    typeof raw.mappingId !== 'string' ||
    typeof raw.syncMode !== 'string' ||
    typeof raw.writeStrategy !== 'string' ||
    typeof raw.status !== 'string' ||
    typeof raw.isEnabled !== 'boolean' ||
    typeof raw.pipelineVersion !== 'number'
  ) {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected pipeline record format from the backend.',
    })
  }
  return raw as unknown as PipelineRecord
}

export async function getConnectorCapabilities(
  options: PipelineRequestOptions = {},
): Promise<ConnectorCapability[]> {
  const payload = await requestPipelineJson<ConnectorCapabilityListResponse>(
    `${PIPELINES_ENDPOINT}/capabilities`,
    { method: 'GET' },
    options,
  )
  if (!isPlainRecord(payload) || !Array.isArray(payload.items)) {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected connector capabilities response from the backend.',
    })
  }
  return payload.items
}

export async function listPipelines(
  params: ListPipelinesParams = {},
  options: PipelineRequestOptions = {},
): Promise<PipelineListResponse> {
  const search = new URLSearchParams()
  if (params.sourceConnectionId) {
    search.set('sourceConnectionId', params.sourceConnectionId)
  }
  if (params.destinationConnectionId) {
    search.set('destinationConnectionId', params.destinationConnectionId)
  }
  if (params.mappingId) {
    search.set('mappingId', params.mappingId)
  }
  if (params.status) {
    search.set('status', params.status)
  }
  if (typeof params.isEnabled === 'boolean') {
    search.set('isEnabled', String(params.isEnabled))
  }
  if (params.includeArchived) {
    search.set('includeArchived', 'true')
  }
  if (params.q?.trim()) {
    search.set('q', params.q.trim())
  }
  if (typeof params.limit === 'number') {
    search.set('limit', String(params.limit))
  }
  if (typeof params.offset === 'number') {
    search.set('offset', String(params.offset))
  }
  const queryStr = search.toString()
  const path = queryStr ? `${PIPELINES_ENDPOINT}?${queryStr}` : PIPELINES_ENDPOINT

  const payload = await requestPipelineJson<PipelineListResponse>(
    path,
    { method: 'GET' },
    options,
  )
  if (
    !isPlainRecord(payload) ||
    !Array.isArray(payload.items) ||
    typeof payload.total !== 'number'
  ) {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected pipeline list format from the backend.',
    })
  }
  return {
    items: payload.items.map(assertValidPipelineRecord),
    total: payload.total,
    limit: typeof payload.limit === 'number' ? payload.limit : 50,
    offset: typeof payload.offset === 'number' ? payload.offset : 0,
  }
}

export async function getPipeline(
  pipelineId: string,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const raw = await requestPipelineJson<unknown>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}`,
    { method: 'GET' },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function createPipeline(
  payload: CreatePipelinePayload,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const raw = await requestPipelineJson<unknown>(
    PIPELINES_ENDPOINT,
    { method: 'POST', bodyPayload: payload },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function updatePipeline(
  pipelineId: string,
  payload: UpdatePipelinePayload,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const raw = await requestPipelineJson<unknown>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}`,
    { method: 'PUT', bodyPayload: payload },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function validatePipeline(
  pipelineId: string,
  expectedVersion?: number,
  options: PipelineRequestOptions = {},
): Promise<PipelineValidationResponse> {
  const bodyPayload =
    typeof expectedVersion === 'number' ? { expectedVersion } : undefined
  const raw = await requestPipelineJson<PipelineValidationResponse>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/validate`,
    { method: 'POST', bodyPayload },
    options,
  )
  if (
    !isPlainRecord(raw) ||
    typeof raw.pipelineId !== 'string' ||
    typeof raw.status !== 'string' ||
    !isPlainRecord(raw.validationSummary)
  ) {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected pipeline validation response.',
    })
  }
  return raw as unknown as PipelineValidationResponse
}

export async function enablePipeline(
  pipelineId: string,
  expectedVersion?: number,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const bodyPayload =
    typeof expectedVersion === 'number' ? { expectedVersion } : undefined
  const raw = await requestPipelineJson<unknown>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/enable`,
    { method: 'POST', bodyPayload },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function disablePipeline(
  pipelineId: string,
  expectedVersion?: number,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const bodyPayload =
    typeof expectedVersion === 'number' ? { expectedVersion } : undefined
  const raw = await requestPipelineJson<unknown>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/disable`,
    { method: 'POST', bodyPayload },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function archivePipeline(
  pipelineId: string,
  expectedVersion?: number,
  options: PipelineRequestOptions = {},
): Promise<PipelineRecord> {
  const bodyPayload =
    typeof expectedVersion === 'number' ? { expectedVersion } : undefined
  const raw = await requestPipelineJson<unknown>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/archive`,
    { method: 'POST', bodyPayload },
    options,
  )
  return assertValidPipelineRecord(raw)
}

export async function getPipelineCursor(
  pipelineId: string,
  options: PipelineRequestOptions = {},
): Promise<PipelineCursorStateResponse> {
  const raw = await requestPipelineJson<PipelineCursorStateResponse>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/cursor`,
    { method: 'GET' },
    options,
  )
  if (!isPlainRecord(raw) || typeof raw.pipelineId !== 'string') {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected pipeline cursor response.',
    })
  }
  return raw as unknown as PipelineCursorStateResponse
}

export async function resetPipelineCursor(
  pipelineId: string,
  payload: ResetCursorPayload = {},
  options: PipelineRequestOptions = {},
): Promise<PipelineCursorStateResponse> {
  const raw = await requestPipelineJson<PipelineCursorStateResponse>(
    `${PIPELINES_ENDPOINT}/${encodeURIComponent(pipelineId)}/cursor/reset`,
    { method: 'POST', bodyPayload: payload },
    options,
  )
  if (!isPlainRecord(raw) || typeof raw.pipelineId !== 'string') {
    throw new PipelineApiClientError({
      status: 502,
      errorCode: 'SERVER_ERROR',
      message: 'Received an unexpected pipeline cursor reset response.',
    })
  }
  return raw as unknown as PipelineCursorStateResponse
}
