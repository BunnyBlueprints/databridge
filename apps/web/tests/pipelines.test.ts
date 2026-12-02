import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  buildCreatePipelinePayload,
  buildPartialPipelineUpdatePayload,
  filterMappingsForPipeline,
  getEligibleConflictKeyFields,
  getEligibleCursorFields,
  getPipelineStatusDisplay,
  pipelineRecordToFormState,
  validatePipelineFormBeforeSubmit,
} from '../src/components/pipelines/pipelineHelpers.ts'
import {
  archivePipeline,
  createPipeline,
  disablePipeline,
  enablePipeline,
  getConnectorCapabilities,
  getPipeline,
  listPipelines,
  PipelineApiClientError,
  updatePipeline,
  validatePipeline,
} from '../src/services/pipelineService.ts'
import type { MappingRecord } from '../src/types/mapping.ts'
import type {
  ConnectorCapability,
  PipelineRecord,
} from '../src/types/pipeline.ts'
import type { SchemaField } from '../src/types/schema.ts'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webSrcDir = path.resolve(__dirname, '..', 'src')

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const SRC_CONN_ID = '11111111-1111-4111-8111-111111111111'
const DST_CONN_ID = '22222222-2222-4222-8222-222222222222'
const MAP_ID = '33333333-3333-4333-8333-333333333333'
const PIPE_ID = '44444444-4444-4444-8444-444444444444'

function makeSamplePipeline(
  overrides: Partial<PipelineRecord> = {},
): PipelineRecord {
  return {
    id: PIPE_ID,
    name: 'Customers Sync',
    description: 'Sync customers table',
    sourceConnectionId: SRC_CONN_ID,
    sourceObjectKey: 'public.customers',
    destinationConnectionId: DST_CONN_ID,
    destinationObjectKey: 'dw.customers',
    mappingId: MAP_ID,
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
    status: 'draft',
    isEnabled: true,
    pipelineVersion: 1,
    lastValidatedMappingVersion: null,
    lastValidatedSourceFingerprint: null,
    lastValidatedDestinationFingerprint: null,
    validationSummary: null,
    archivedAt: null,
    createdAt: '2026-11-28T00:00:00+00:00',
    updatedAt: '2026-11-28T00:00:00+00:00',
    sourceConnection: {
      id: SRC_CONN_ID,
      name: 'PG Source',
      connectorType: 'PostgreSQL',
      status: 'Connected',
    },
    destinationConnection: {
      id: DST_CONN_ID,
      name: 'MySQL DW',
      connectorType: 'MySQL',
      status: 'Connected',
    },
    mapping: {
      id: MAP_ID,
      name: 'Customer Map',
      status: 'valid',
      mappingVersion: 1,
      sourceObjectKey: 'public.customers',
      destinationObjectKey: 'dw.customers',
      sourceSchemaFingerprint: 'a'.repeat(64),
      destinationSchemaFingerprint: 'b'.repeat(64),
      ruleCount: 2,
    },
    driftStatus: {
      hasSchemaDrift: false,
      sourceDriftDetected: false,
      destinationDriftDetected: false,
      mappingVersionChanged: false,
      requiresRevalidation: true,
      currentSourceFingerprint: 'a'.repeat(64),
      currentDestinationFingerprint: 'b'.repeat(64),
    },
    ...overrides,
  }
}

test('pipelineService calls CRUD, capabilities, validate, enable/disable, and archive endpoints correctly', async () => {
  const sample = makeSamplePipeline()
  const calls: Array<{ url: string; method: string; body?: string }> = []

  const fakeFetch: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.toString()
    const method = init?.method ?? 'GET'
    const body = typeof init?.body === 'string' ? init.body : undefined
    calls.push({ url, method, body })

    if (url.endsWith('/api/v1/pipelines/capabilities')) {
      return jsonResponse({
        items: [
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
            executionImplemented: false,
            restrictions: [],
          },
        ],
      })
    }
    if (url.includes('/api/v1/pipelines?') && method === 'GET') {
      return jsonResponse({ items: [sample], total: 1, limit: 20, offset: 0 })
    }
    if (url.endsWith('/api/v1/pipelines') && method === 'POST') {
      return jsonResponse(sample, 201)
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}`) && method === 'GET') {
      return jsonResponse(sample)
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}`) && method === 'PUT') {
      return jsonResponse({ ...sample, pipelineVersion: 2 })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/validate`)) {
      return jsonResponse({
        pipelineId: PIPE_ID,
        pipelineVersion: 2,
        status: 'ready',
        validationSummary: {
          isValid: true,
          errorCount: 0,
          warningCount: 0,
          issues: [],
          validatedAt: '2026-11-28T00:05:00+00:00',
        },
      })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/disable`)) {
      return jsonResponse({ ...sample, status: 'disabled', isEnabled: false })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/enable`)) {
      return jsonResponse({ ...sample, status: 'draft', isEnabled: true })
    }
    if (url.endsWith(`/api/v1/pipelines/${PIPE_ID}/archive`)) {
      return jsonResponse({ ...sample, status: 'archived', isEnabled: false })
    }
    return jsonResponse({ errorCode: 'NOT_FOUND', message: 'Missing' }, 404)
  }

  const caps = await getConnectorCapabilities({ fetcher: fakeFetch })
  assert.equal(caps[0]?.connectorType, 'PostgreSQL')
  assert.equal(caps[0]?.executionImplemented, false)

  const listed = await listPipelines(
    {
      q: 'Customers',
      status: 'draft',
      isEnabled: true,
      limit: 20,
      offset: 0,
    },
    { fetcher: fakeFetch },
  )
  assert.equal(listed.total, 1)
  assert.equal(listed.items[0]?.id, PIPE_ID)

  const created = await createPipeline(
    {
      name: sample.name,
      description: sample.description,
      sourceConnectionId: SRC_CONN_ID,
      sourceObjectKey: 'public.customers',
      destinationConnectionId: DST_CONN_ID,
      destinationObjectKey: 'dw.customers',
      mappingId: MAP_ID,
      syncMode: 'full',
      syncConfig: sample.syncConfig,
      writeStrategy: 'upsert',
      writeConfig: sample.writeConfig,
    },
    { fetcher: fakeFetch },
  )
  assert.equal(created.pipelineVersion, 1)

  const fetched = await getPipeline(PIPE_ID, { fetcher: fakeFetch })
  assert.equal(fetched.id, PIPE_ID)

  const updated = await updatePipeline(
    PIPE_ID,
    { description: 'Updated desc', expectedVersion: 1 },
    { fetcher: fakeFetch },
  )
  assert.equal(updated.pipelineVersion, 2)

  const validated = await validatePipeline(PIPE_ID, 2, { fetcher: fakeFetch })
  assert.equal(validated.status, 'ready')

  const disabled = await disablePipeline(PIPE_ID, 2, { fetcher: fakeFetch })
  assert.equal(disabled.isEnabled, false)

  const enabled = await enablePipeline(PIPE_ID, 3, { fetcher: fakeFetch })
  assert.equal(enabled.status, 'draft')

  const archived = await archivePipeline(PIPE_ID, 4, { fetcher: fakeFetch })
  assert.equal(archived.status, 'archived')
  assert.ok(calls.length === 9)
})

test('pipelineService sanitizes HTML/secret errors and handles 409 conflicts and aborts', async () => {
  await assert.rejects(
    () =>
      updatePipeline(
        PIPE_ID,
        { name: 'Stale', expectedVersion: 1 },
        {
          fetcher: async () =>
            jsonResponse(
              {
                errorCode: 'PIPELINE_VERSION_CONFLICT',
                message: 'postgresql://user:supersecret@10.0.0.5/db modified',
              },
              409,
            ),
        },
      ),
    (err: unknown) => {
      assert.ok(err instanceof PipelineApiClientError)
      assert.equal(err.errorCode, 'PIPELINE_VERSION_CONFLICT')
      assert.equal(err.status, 409)
      assert.ok(!err.message.includes('supersecret'))
      assert.ok(!err.message.includes('10.0.0.5'))
      return true
    },
  )

  await assert.rejects(
    () =>
      getPipeline(PIPE_ID, {
        fetcher: async () =>
          new Response('<html><body>502 Bad Gateway</body></html>', {
            status: 502,
          }),
      }),
    (err: unknown) => {
      assert.ok(err instanceof PipelineApiClientError)
      assert.equal(err.status, 502)
      assert.ok(!err.message.includes('<html'))
      return true
    },
  )

  const controller = new AbortController()
  controller.abort()
  await assert.rejects(
    () =>
      listPipelines(
        {},
        {
          signal: controller.signal,
          fetcher: async () => jsonResponse({ items: [], total: 0 }),
        },
      ),
    (err: unknown) =>
      err instanceof PipelineApiClientError && err.isAborted === true,
  )
})

test('pipelineHelpers computes partial diffs, cursor/key filters, status badges, and validation guards', () => {
  const saved = makeSamplePipeline()
  const form = pipelineRecordToFormState(saved)
  form.description = 'Updated description only'

  const partial = buildPartialPipelineUpdatePayload(saved, form)
  assert.deepEqual(partial, {
    expectedVersion: 1,
    description: 'Updated description only',
  })

  form.syncMode = 'incremental'
  form.cursorStrategy = 'timestamp'
  form.cursorFieldPath = 'updated_at'
  const createPayload = buildCreatePipelinePayload(form)
  assert.equal(createPayload.syncMode, 'incremental')
  assert.equal(createPayload.syncConfig.cursorFieldPath, 'updated_at')

  const sampleFields: SchemaField[] = [
    {
      id: 'f1',
      schemaObjectId: 'o1',
      fieldPath: 'id',
      fieldName: 'id',
      nativeType: 'bigint',
      canonicalType: 'integer',
      nullable: false,
      isRequired: true,
      primaryKey: true,
      uniqueKey: false,
      ordinalPosition: 0,
      discoverySource: 'catalog',
      metadata: {},
      createdAt: '',
      updatedAt: '',
    },
    {
      id: 'f2',
      schemaObjectId: 'o1',
      fieldPath: 'updated_at',
      fieldName: 'updated_at',
      nativeType: 'timestamptz',
      canonicalType: 'datetime',
      nullable: false,
      isRequired: true,
      primaryKey: false,
      uniqueKey: false,
      ordinalPosition: 1,
      discoverySource: 'catalog',
      metadata: {},
      createdAt: '',
      updatedAt: '',
    },
  ]
  assert.deepEqual(
    getEligibleCursorFields(sampleFields, 'timestamp').map((f) => f.fieldPath),
    ['updated_at'],
  )
  assert.deepEqual(
    getEligibleCursorFields(sampleFields, 'monotonic_id').map(
      (f) => f.fieldPath,
    ),
    ['id'],
  )
  assert.deepEqual(
    getEligibleConflictKeyFields(sampleFields, 'PostgreSQL').map(
      (f) => f.fieldPath,
    ),
    ['id'],
  )

  const mappings: MappingRecord[] = [
    {
      id: MAP_ID,
      name: 'Match',
      description: null,
      sourceConnectionId: SRC_CONN_ID,
      sourceObjectKey: 'public.customers',
      destinationConnectionId: DST_CONN_ID,
      destinationObjectKey: 'dw.customers',
      status: 'valid',
      mappingVersion: 1,
      sourceSchemaFingerprint: null,
      destinationSchemaFingerprint: null,
      validationSummary: null,
      rules: [],
      createdAt: '',
      updatedAt: '',
    },
    {
      id: 'other',
      name: 'Wrong Obj',
      description: null,
      sourceConnectionId: SRC_CONN_ID,
      sourceObjectKey: 'public.orders',
      destinationConnectionId: DST_CONN_ID,
      destinationObjectKey: 'dw.customers',
      status: 'valid',
      mappingVersion: 1,
      sourceSchemaFingerprint: null,
      destinationSchemaFingerprint: null,
      validationSummary: null,
      rules: [],
      createdAt: '',
      updatedAt: '',
    },
  ]
  assert.deepEqual(
    filterMappingsForPipeline(mappings, form).map((m) => m.id),
    [MAP_ID],
  )

  assert.equal(getPipelineStatusDisplay('ready', true).label, 'Ready')
  assert.equal(getPipelineStatusDisplay('disabled', false).label, 'Disabled')
  assert.equal(getPipelineStatusDisplay('archived', false).label, 'Archived')

  const capMap = new Map<'CSV' | 'PostgreSQL', ConnectorCapability>([
    [
      'CSV',
      {
        connectorType: 'CSV',
        canDiscoverSchemas: true,
        canExtractData: false,
        canWriteData: false,
        supportsInsertOnly: false,
        supportsUpsert: false,
        supportsReplaceDataset: false,
        supportsIncrementalTimestamp: false,
        supportsIncrementalMonotonicId: false,
        supportsConflictKeys: false,
        supportsTransactionalWrites: false,
        supportedObjectTypesForWrite: [],
        executionImplemented: false,
        restrictions: [],
      },
    ],
  ])
  assert.ok(
    validatePipelineFormBeforeSubmit(form, capMap, 'CSV', 'PostgreSQL')?.includes(
      'cannot be used for persistent pipeline extraction',
    ),
  )
})

test('Pipeline frontend modules never use browser storage, eval, secrets, or mock fallbacks', () => {
  const filesToCheck = [
    path.join(webSrcDir, 'types', 'pipeline.ts'),
    path.join(webSrcDir, 'services', 'pipelineService.ts'),
    path.join(webSrcDir, 'pages', 'PipelinesPage.tsx'),
    ...fs
      .readdirSync(path.join(webSrcDir, 'components', 'pipelines'))
      .map((f) => path.join(webSrcDir, 'components', 'pipelines', f)),
  ]
  for (const filePath of filesToCheck) {
    const content = fs.readFileSync(filePath, 'utf8')
    assert.ok(!content.includes('localStorage'), `localStorage in ${filePath}`)
    assert.ok(!content.includes('sessionStorage'), `sessionStorage in ${filePath}`)
    assert.ok(!/\beval\s*\(/.test(content), `eval() in ${filePath}`)
    assert.ok(!content.includes('new Function'), `new Function in ${filePath}`)
    assert.ok(!content.includes('mockDashboardData'), `mock data in ${filePath}`)
  }
})
