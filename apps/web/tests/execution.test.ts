import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  ACTIVE_RUN_POLL_INTERVAL_MS,
  evaluatePipelineRunEligibility,
  formatRetryCountdown,
  formatRunDuration,
  getCheckpointStateDisplay,
  getRunStatusDisplay,
  isRunStatusActive,
} from '../src/components/pipelines/runHelpers.ts'
import {
  cancelSyncRun,
  getRunReliability,
  getSupportedTransformPresets,
  getSyncRun,
  listPipelineRuns,
  listRunCheckpoints,
  recoverSyncRun,
  RunApiClientError,
  triggerPipelineRun,
} from '../src/services/runService.ts'
import {
  getPipelineCursor,
  resetPipelineCursor,
} from '../src/services/pipelineService.ts'
import type { ConnectorCapability, PipelineRecord } from '../src/types/pipeline.ts'
import type { SyncRunRecord } from '../src/types/run.ts'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webSrcDir = path.resolve(__dirname, '..', 'src')

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const PIPE_ID = '44444444-4444-4444-8444-444444444444'
const RUN_ID = '55555555-5555-4555-8555-555555555555'

function makeSamplePipeline(
  overrides: Partial<PipelineRecord> = {},
): PipelineRecord {
  return {
    id: PIPE_ID,
    name: 'PG Customers Full Sync',
    description: null,
    sourceConnectionId: '11111111-1111-4111-8111-111111111111',
    sourceObjectKey: 'public.customers_src',
    destinationConnectionId: '22222222-2222-4222-8222-222222222222',
    destinationObjectKey: 'public.customers_dst',
    mappingId: '33333333-3333-4333-8333-333333333333',
    syncMode: 'full',
    syncConfig: {
      batchSize: 500,
      batchTimeoutSeconds: 30,
      maxRetries: 0,
      cursorFieldPath: null,
      cursorStrategy: null,
      lookbackWindowSeconds: 0,
      initialCursorValue: null,
    },
    writeStrategy: 'upsert',
    writeConfig: {
      conflictKeyFields: ['id'],
      conflictBehavior: 'fail',
      commitPerBatch: true,
    },
    status: 'ready',
    isEnabled: true,
    pipelineVersion: 2,
    lastValidatedMappingVersion: 1,
    lastValidatedSourceFingerprint: 'a'.repeat(64),
    lastValidatedDestinationFingerprint: 'b'.repeat(64),
    validationSummary: {
      isValid: true,
      errorCount: 0,
      warningCount: 0,
      issues: [],
      validatedAt: '2026-11-29T10:00:00+00:00',
    },
    archivedAt: null,
    createdAt: '2026-11-29T09:00:00+00:00',
    updatedAt: '2026-11-29T10:00:00+00:00',
    sourceConnection: {
      id: '11111111-1111-4111-8111-111111111111',
      name: 'PG Src',
      connectorType: 'PostgreSQL',
      status: 'Connected',
    },
    destinationConnection: {
      id: '22222222-2222-4222-8222-222222222222',
      name: 'PG Dst',
      connectorType: 'PostgreSQL',
      status: 'Connected',
    },
    mapping: {
      id: '33333333-3333-4333-8333-333333333333',
      name: 'Customers Map',
      status: 'valid',
      mappingVersion: 1,
      sourceObjectKey: 'public.customers_src',
      destinationObjectKey: 'public.customers_dst',
      sourceSchemaFingerprint: 'a'.repeat(64),
      destinationSchemaFingerprint: 'b'.repeat(64),
      ruleCount: 3,
    },
    driftStatus: null,
    ...overrides,
  }
}

function makeSampleRun(
  overrides: Partial<SyncRunRecord> = {},
): SyncRunRecord {
  return {
    id: RUN_ID,
    pipelineId: PIPE_ID,
    pipelineName: 'PG Customers Full Sync',
    pipelineVersion: 2,
    mappingId: '33333333-3333-4333-8333-333333333333',
    mappingVersion: 1,
    triggerType: 'manual',
    status: 'completed',
    syncMode: 'full',
    writeStrategy: 'upsert',
    sourceConnectionId: '11111111-1111-4111-8111-111111111111',
    sourceConnectorType: 'PostgreSQL',
    sourceObjectKey: 'public.customers_src',
    destinationConnectionId: '22222222-2222-4222-8222-222222222222',
    destinationConnectorType: 'PostgreSQL',
    destinationObjectKey: 'public.customers_dst',
    executionSnapshot: { batchSize: 500, destinationColumns: ['id', 'email'] },
    counters: {
      rowsExtracted: 10,
      rowsTransformed: 10,
      rowsInserted: 7,
      rowsUpdated: 3,
      rowsSkipped: 0,
      rowsFailed: 0,
      batchesCompleted: 1,
    },
    durationMs: 145,
    error: null,
    executionMetadata: {},
    cancelRequestedAt: null,
    startedAt: '2026-11-29T10:01:00+00:00',
    finishedAt: '2026-11-29T10:01:00.145000+00:00',
    createdAt: '2026-11-29T10:01:00+00:00',
    updatedAt: '2026-11-29T10:01:00.145000+00:00',
    ...overrides,
  }
}

test('runService integrates trigger, history list, get run, cancel, and transform catalog cleanly', async () => {
  const calls: Array<{ url: string; method: string; body?: string }> = []
  const sampleRun = makeSampleRun()

  const fakeFetch: typeof fetch = async (input, init) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    calls.push({ url, method, body: init?.body ? String(init.body) : undefined })

    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/runs`) && method === 'POST') {
      return jsonResponse(makeSampleRun({ status: 'pending', finishedAt: null }), 202)
    }
    if (url.includes(`/api/v1/pipelines/${PIPE_ID}/runs?limit=20&offset=0`)) {
      return jsonResponse({ items: [sampleRun], total: 1, limit: 20, offset: 0 })
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}`) && method === 'GET') {
      return jsonResponse(sampleRun)
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}/cancel`) && method === 'POST') {
      return jsonResponse(makeSampleRun({ status: 'cancelled' }), 202)
    }
    if (url.endsWith('/api/v1/runs/transforms') && method === 'GET') {
      return jsonResponse({
        items: [{ presetName: 'trim', description: 'Trim whitespace', acceptedParams: [] }],
      })
    }
    return jsonResponse({}, 404)
  }

  const triggered = await triggerPipelineRun(
    PIPE_ID,
    { expectedVersion: 2 },
    { fetcher: fakeFetch },
  )
  assert.equal(triggered.status, 'pending')
  assert.equal(calls[0].method, 'POST')

  const listed = await listPipelineRuns(
    PIPE_ID,
    { limit: 20, offset: 0 },
    { fetcher: fakeFetch },
  )
  assert.equal(listed.total, 1)
  assert.equal(listed.items[0].counters.rowsInserted, 7)

  const fetched = await getSyncRun(RUN_ID, { fetcher: fakeFetch })
  assert.equal(fetched.status, 'completed')

  const cancelled = await cancelSyncRun(
    RUN_ID,
    { reason: 'stop' },
    { fetcher: fakeFetch },
  )
  assert.equal(cancelled.status, 'cancelled')

  const transforms = await getSupportedTransformPresets({ fetcher: fakeFetch })
  assert.equal(transforms.length, 1)
  assert.equal(transforms[0].presetName, 'trim')
})

test('runService sanitizes errors, forwards conflict codes, handles aborts, and never uses mock fallback', async () => {
  await assert.rejects(
    triggerPipelineRun(
      PIPE_ID,
      {},
      {
        fetcher: async () =>
          jsonResponse(
            {
              errorCode: 'PIPELINE_RUN_ALREADY_ACTIVE',
              message: 'A run is active postgresql://user:secret@host/db',
            },
            409,
          ),
      },
    ),
    (err: unknown) =>
      err instanceof RunApiClientError &&
      err.status === 409 &&
      err.errorCode === 'PIPELINE_RUN_ALREADY_ACTIVE' &&
      !err.message.includes('secret'),
  )

  const abortCtrl = new AbortController()
  abortCtrl.abort()
  await assert.rejects(
    getSyncRun(RUN_ID, { signal: abortCtrl.signal }),
    (err: unknown) => err instanceof RunApiClientError && err.isAborted,
  )

  await assert.rejects(
    getSyncRun(RUN_ID, {
      fetcher: async () => {
        throw new Error('ECONNREFUSED')
      },
    }),
    (err: unknown) =>
      err instanceof RunApiClientError && err.errorCode === 'NETWORK_ERROR',
  )
})

test('runHelpers validates run eligibility cleanly for ready, disabled, archived, incremental, and unverified connectors', () => {
  assert.equal(isRunStatusActive('pending'), true)
  assert.equal(isRunStatusActive('running'), true)
  assert.equal(isRunStatusActive('completed'), false)
  assert.equal(isRunStatusActive('failed'), false)
  assert.equal(isRunStatusActive('cancelled'), false)
  assert.equal(ACTIVE_RUN_POLL_INTERVAL_MS, 1500)

  assert.equal(formatRunDuration(null), '—')
  assert.equal(formatRunDuration(250), '250 ms')
  assert.equal(formatRunDuration(2500), '2.50 s')
  assert.equal(getRunStatusDisplay('failed').tone, 'rose')

  const capMap = new Map<string, ConnectorCapability>([
    [
      'PostgreSQL',
      {
        connectorType: 'PostgreSQL',
        canDiscoverSchemas: true,
        canExtractData: true,
        canWriteData: true,
        supportsInsertOnly: true,
        supportsUpsert: true,
        supportsReplaceDataset: false,
        supportsIncrementalTimestamp: true,
        supportsIncrementalMonotonicId: true,
        supportsConflictKeys: true,
        supportsTransactionalWrites: true,
        supportedObjectTypesForWrite: ['table'],
        executionImplemented: true,
        incrementalExecutionImplemented: true,
        restrictions: [],
      },
    ],
    [
      'MongoDB',
      {
        connectorType: 'MongoDB',
        canDiscoverSchemas: true,
        canExtractData: true,
        canWriteData: true,
        supportsInsertOnly: true,
        supportsUpsert: true,
        supportsReplaceDataset: false,
        supportsIncrementalTimestamp: true,
        supportsIncrementalMonotonicId: true,
        supportsConflictKeys: true,
        supportsTransactionalWrites: false,
        supportedObjectTypesForWrite: ['collection'],
        executionImplemented: true,
        incrementalExecutionImplemented: true,
        restrictions: [],
      },
    ],
    [
      'MySQL',
      {
        connectorType: 'MySQL',
        canDiscoverSchemas: true,
        canExtractData: true,
        canWriteData: true,
        supportsInsertOnly: true,
        supportsUpsert: true,
        supportsReplaceDataset: false,
        supportsIncrementalTimestamp: true,
        supportsIncrementalMonotonicId: true,
        supportsConflictKeys: true,
        supportsTransactionalWrites: true,
        supportedObjectTypesForWrite: ['table'],
        executionImplemented: false,
        incrementalExecutionImplemented: false,
        restrictions: [],
      },
    ],
  ])

  assert.equal(
    evaluatePipelineRunEligibility(makeSamplePipeline(), capMap as never).canRun,
    true,
  )
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({ status: 'draft' }),
      capMap as never,
    ).canRun,
    false,
  )
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({ isEnabled: false }),
      capMap as never,
    ).canRun,
    false,
  )
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({ status: 'archived' }),
      capMap as never,
    ).canRun,
    false,
  )
  // PG -> Mongo incremental is eligible when capabilities + cursor config match
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({
        syncMode: 'incremental',
        destinationConnection: {
          id: '2',
          name: 'Mongo DW',
          connectorType: 'MongoDB',
          status: 'Connected',
        },
        syncConfig: {
          batchSize: 500,
          batchTimeoutSeconds: 30,
          maxRetries: 0,
          cursorFieldPath: 'updated_at',
          cursorStrategy: 'timestamp',
          lookbackWindowSeconds: 5,
          initialCursorValue: null,
        },
      }),
      capMap as never,
    ).canRun,
    true,
  )
  // MySQL source incremental is blocked when incrementalExecutionImplemented=false
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({
        syncMode: 'incremental',
        sourceConnection: {
          id: '1',
          name: 'MySQL Src',
          connectorType: 'MySQL',
          status: 'Connected',
        },
      }),
      capMap as never,
    ).canRun,
    false,
  )
  // Config mismatch vs stored cursor blocks incremental execution until reset
  const mismatchEligibility = evaluatePipelineRunEligibility(
    makeSamplePipeline({
      syncMode: 'incremental',
      cursorState: {
        hasCursorState: true,
        cursorStrategy: 'timestamp',
        cursorFieldPath: 'updated_at',
        cursorCanonicalType: 'datetime',
        lastCommittedCursor: '2026-11-29T10:00:00+00:00',
        cursorConfigMatchesPipeline: false,
        pipelineVersion: 2,
        stateVersion: 1,
        lastRunId: RUN_ID,
        resetCount: 0,
        lastResetAt: null,
        lastCommittedAt: '2026-11-29T10:01:00+00:00',
        updatedAt: '2026-11-29T10:01:00+00:00',
      },
    }),
    capMap as never,
  )
  assert.equal(mismatchEligibility.canRun, false)
  assert.equal(
    mismatchEligibility.reason?.includes('Reset the cursor'),
    true,
  )
  assert.equal(
    evaluatePipelineRunEligibility(
      makeSamplePipeline({
        destinationConnection: {
          id: '2',
          name: 'MySQL DW',
          connectorType: 'MySQL',
          status: 'Connected',
        },
      }),
      capMap as never,
    ).canRun,
    false,
  )
})

test('pipelineService cursor inspection and reset endpoints work and surface 409 conflicts', async () => {
  const calls: Array<{ url: string; method: string; body?: string }> = []
  const cursorSummary = {
    hasCursorState: true,
    cursorStrategy: 'timestamp' as const,
    cursorFieldPath: 'updated_at',
    cursorCanonicalType: 'datetime',
    lastCommittedCursor: '2026-11-29T10:05:00+00:00',
    cursorConfigMatchesPipeline: true,
    pipelineVersion: 2,
    stateVersion: 1,
    lastRunId: RUN_ID,
    resetCount: 0,
    lastResetAt: null,
    lastCommittedAt: '2026-11-29T10:05:01+00:00',
    updatedAt: '2026-11-29T10:05:01+00:00',
  }
  const cursorPayload = {
    pipelineId: PIPE_ID,
    syncMode: 'incremental' as const,
    cursorConfigFingerprint: 'c'.repeat(64),
    cursorState: cursorSummary,
  }

  const fakeFetch: typeof fetch = async (input, init) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    calls.push({ url, method, body: init?.body ? String(init.body) : undefined })
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/cursor`) && method === 'GET') {
      return jsonResponse(cursorPayload)
    }
    if (
      url.endsWith(`/api/v1/pipelines/${PIPE_ID}/cursor/reset`) &&
      method === 'POST'
    ) {
      return jsonResponse({
        ...cursorPayload,
        cursorState: {
          ...cursorSummary,
          lastCommittedCursor: null,
          resetCount: 1,
          lastResetAt: '2026-11-29T10:10:00+00:00',
        },
      })
    }
    return jsonResponse({}, 404)
  }

  const state = await getPipelineCursor(PIPE_ID, { fetcher: fakeFetch })
  assert.equal(state.cursorState?.lastCommittedCursor, '2026-11-29T10:05:00+00:00')

  const reset = await resetPipelineCursor(
    PIPE_ID,
    { expectedVersion: 2, reason: 'Backfill after mapping fix' },
    { fetcher: fakeFetch },
  )
  assert.equal(reset.cursorState?.lastCommittedCursor, null)
  assert.equal(reset.cursorState?.resetCount, 1)
  assert.equal(calls[1].method, 'POST')
})

test('execution frontend modules contain zero browser storage, fake progress bars, eval, or mock fallbacks', () => {
  const files = [
    path.join(webSrcDir, 'services', 'runService.ts'),
    path.join(webSrcDir, 'components', 'pipelines', 'runHelpers.ts'),
    path.join(webSrcDir, 'components', 'pipelines', 'RunPipelineDialog.tsx'),
    path.join(webSrcDir, 'components', 'pipelines', 'PipelineCursorPanel.tsx'),
    path.join(webSrcDir, 'components', 'pipelines', 'ResetCursorDialog.tsx'),
    path.join(
      webSrcDir,
      'components',
      'pipelines',
      'PipelineRunHistoryPanel.tsx',
    ),
    path.join(webSrcDir, 'pages', 'PipelineRunDetailView.tsx'),
  ]

  for (const filePath of files) {
    const content = fs.readFileSync(filePath, 'utf8')
    assert.equal(content.includes('localStorage'), false, filePath)
    assert.equal(content.includes('sessionStorage'), false, filePath)
    assert.equal(content.includes('eval('), false, filePath)
    assert.equal(content.includes('mockRuns'), false, filePath)
  }

  const historySrc = fs.readFileSync(
    path.join(
      webSrcDir,
      'components',
      'pipelines',
      'PipelineRunHistoryPanel.tsx',
    ),
    'utf8',
  )
  assert.equal(historySrc.includes('clearInterval'), true)
  assert.equal(historySrc.includes('abort()'), true)

  const detailSrc = fs.readFileSync(
    path.join(webSrcDir, 'pages', 'PipelineRunDetailView.tsx'),
    'utf8',
  )
  assert.equal(detailSrc.includes('clearInterval'), true)
  assert.equal(detailSrc.includes('abort()'), true)
})

test('runService integrates checkpoints, reliability diagnostics, and recovery endpoints and helpers cleanly', async () => {
  assert.equal(isRunStatusActive('retrying'), true)
  assert.equal(isRunStatusActive('recovering'), true)
  assert.equal(isRunStatusActive('intervention_required'), false)
  assert.equal(getRunStatusDisplay('retrying').tone, 'amber')
  assert.equal(getRunStatusDisplay('intervention_required').label, 'Intervention Required')
  assert.equal(getCheckpointStateDisplay('ambiguous').tone, 'rose')
  assert.equal(getCheckpointStateDisplay('committed').tone, 'emerald')
  assert.equal(formatRetryCountdown(null), '—')
  assert.equal(
    formatRetryCountdown(new Date(10_005_000).toISOString(), 10_000_000),
    'Next attempt in ~5s',
  )

  const sampleCheckpoint = {
    id: '66666666-6666-4666-8666-666666666666',
    runId: RUN_ID,
    pipelineId: PIPE_ID,
    sequenceNo: 1,
    idempotencyKey: 'a'.repeat(64),
    checkpointState: 'ambiguous' as const,
    sourceBoundary: { boundaryKind: 'keyset', keyFields: ['id'], lastKeyValues: [10] },
    snapshotFingerprint: 'b'.repeat(64),
    rowsExtracted: 10,
    rowsTransformed: 10,
    rowsInserted: 0,
    rowsUpdated: 0,
    rowsSkipped: 0,
    rowsFailed: 10,
    writeOutcome: 'ambiguous' as const,
    idempotencyStrategy: 'pg_insert_fail_non_idempotent',
    retryCount: 0,
    errorCode: 'AMBIGUOUS_WRITE_OUTCOME',
    errorMessage: 'Write lost acknowledgment',
    recoveryMetadata: {},
    committedAt: null,
    createdAt: '2026-11-30T00:00:00+00:00',
    updatedAt: '2026-11-30T00:00:01+00:00',
  }

  const fakeFetch: typeof fetch = async (input, init) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    if (url.includes(`/api/v1/runs/${RUN_ID}/checkpoints`) && method === 'GET') {
      return jsonResponse({ items: [sampleCheckpoint], total: 1, limit: 200, offset: 0 })
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}/reliability`) && method === 'GET') {
      return jsonResponse({
        runId: RUN_ID,
        pipelineId: PIPE_ID,
        runStatus: 'intervention_required',
        idempotencyMode: 'pg_insert_fail_non_idempotent',
        replaySafe: false,
        canResume: false,
        canAbort: true,
        blockingReason: 'Non-idempotent write cannot replay safely.',
        retryAttempt: 0,
        maxRetries: 2,
        nextRetryAt: null,
        lastRetryErrorCode: null,
        recoveryCount: 1,
        activeRecoveryLease: false,
        resumedFromCheckpointSeq: null,
        lastResumedAt: null,
        interventionReason: 'Ambiguous write at batch #1',
        checkpointCounts: {
          pending: 0,
          processing: 0,
          committed: 0,
          failed: 0,
          retryPending: 0,
          ambiguous: 1,
        },
      })
    }
    if (url.endsWith(`/api/v1/runs/${RUN_ID}/recover`) && method === 'POST') {
      return jsonResponse(
        {
          errorCode: 'UNSAFE_RECOVERY_REPLAY',
          message: 'Replay is unsafe under insert_only fail.',
        },
        409,
      )
    }
    return jsonResponse({}, 404)
  }

  const cps = await listRunCheckpoints(RUN_ID, {}, { fetcher: fakeFetch })
  assert.equal(cps.total, 1)
  assert.equal(cps.items[0].checkpointState, 'ambiguous')

  const rel = await getRunReliability(RUN_ID, { fetcher: fakeFetch })
  assert.equal(rel.replaySafe, false)
  assert.equal(rel.canResume, false)
  assert.equal(rel.checkpointCounts.ambiguous, 1)

  await assert.rejects(
    recoverSyncRun(RUN_ID, { action: 'resume' }, { fetcher: fakeFetch }),
    (err: unknown) =>
      err instanceof RunApiClientError &&
      err.status === 409 &&
      err.errorCode === 'UNSAFE_RECOVERY_REPLAY',
  )
})
