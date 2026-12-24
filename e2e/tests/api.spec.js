import { test, expect, ORDERS, BROKEN, CUSTOMERS, MISSING, LATEST, OPERATIONS } from './fixtures.js'

const TABLE_ENDPOINTS = ['info', 'history', 'schema', 'files', 'health']

async function getJson(request, endpoint, params) {
  const res = await request.get(`/api/${endpoint}`, { params })
  expect(res.status(), await res.text()).toBe(200)
  return res.json()
}

test('the app is healthy', async ({ request }) => {
  expect((await request.get('/health')).status()).toBe(200)
})

test.describe('orders', () => {
  test('info', async ({ request }) => {
    const info = await getJson(request, 'info', { path: ORDERS })
    expect(info).toMatchObject({
      name: 'orders', version: LATEST, num_files: 4, total_rows: 22, partition_columns: ['day'],
    })
    expect(info.total_size_bytes).toBeGreaterThan(0)
  })

  test('history', async ({ request }) => {
    const commits = await getJson(request, 'history', { path: ORDERS })
    expect(commits.map(c => c.operation)).toEqual(OPERATIONS)
    expect(commits.map(c => c.version)).toEqual(OPERATIONS.map((_, i) => LATEST - i))
  })

  test('schema', async ({ request }) => {
    const fields = await getJson(request, 'schema', { path: ORDERS })
    expect(fields.map(f => f.name)).toEqual(['id', 'day'])
    expect(fields[0].type).toContain('long')
    expect(fields[1].type).toContain('string')
  })

  test('files', async ({ request }) => {
    const files = await getJson(request, 'files', { path: ORDERS })
    expect(files.total).toBe(4)
    expect(files.files).toHaveLength(4)
    expect(files.size_buckets['<1MB']).toBe(4)
    expect(files.error).toBeUndefined()
  })

  test('health', async ({ request }) => {
    const health = await getJson(request, 'health', { path: ORDERS })
    expect(health.current_version).toBe(LATEST)
    expect(health.last_vacuum.version).toBe(12)
    expect(health.last_optimize.version).toBe(10)
    expect(health).toMatchObject({
      last_checkpoint_version: 12, versions_since_checkpoint: 1, checkpoint_interval: 100, checkpoint_known: true,
    })
  })
})

test.describe('broken: checkpoint unreadable, so the JSON log is read', () => {
  test('info has no file statistics', async ({ request }) => {
    const info = await getJson(request, 'info', { path: BROKEN })
    expect(info).toMatchObject({ version: LATEST, num_files: null, partition_columns: ['day'] })
  })

  test('history', async ({ request }) => {
    const commits = await getJson(request, 'history', { path: BROKEN })
    expect(commits.map(c => c.operation)).toEqual(OPERATIONS)
    expect(commits.map(c => c.version)).toEqual(OPERATIONS.map((_, i) => LATEST - i))
  })

  test('schema', async ({ request }) => {
    const fields = await getJson(request, 'schema', { path: BROKEN })
    expect(fields.map(f => f.name)).toEqual(['id', 'day'])
    expect(fields[0].type).toContain('long')
  })

  test('files reports an error', async ({ request }) => {
    const files = await getJson(request, 'files', { path: BROKEN })
    expect(files.error).toBeTruthy()
    expect(files.files).toEqual([])
  })

  test('health', async ({ request }) => {
    const health = await getJson(request, 'health', { path: BROKEN })
    expect(health.current_version).toBe(LATEST)
    expect(health.last_vacuum.version).toBe(12)
    expect(health.last_optimize.version).toBe(10)
    expect(health).toMatchObject({
      last_checkpoint_version: 12, versions_since_checkpoint: 1, checkpoint_interval: 100, checkpoint_known: true,
    })
  })
})

test('browse lists both tables', async ({ request }) => {
  const listing = await getJson(request, 'browse', { prefix: 's3://lake/team/' })
  expect(listing.tables).toEqual([`${BROKEN}/`, `${ORDERS}/`])
})

test('browse finds a table without the .delta suffix', async ({ request }) => {
  expect(await getJson(request, 'browse', { prefix: 's3://lake/raw/' })).toMatchObject({
    is_table: false, tables: [`${CUSTOMERS}/`], dirs: [], truncated: false,
  })
  expect(await getJson(request, 'browse', { prefix: CUSTOMERS })).toMatchObject({
    is_table: true, tables: [], dirs: [], truncated: false,
  })
})

for (const endpoint of TABLE_ENDPOINTS) {
  test(`${endpoint} rejects bad requests`, async ({ request }) => {
    const status = async path => (await request.get(`/api/${endpoint}`, { params: { path } })).status()
    expect(await status('/etc/passwd')).toBe(400)
    expect(await status('file:///etc/passwd')).toBe(400)
    expect(await status('s3://another-bucket/orders.delta')).toBe(403)
  })

  test(`${endpoint} of a missing table fails without internal details`, async ({ request }) => {
    const res = await request.get(`/api/${endpoint}`, { params: { path: MISSING } })
    expect(res.status()).toBe(500)
    const body = await res.json()
    expect(Object.keys(body)).toEqual(['detail'])
    expect(body.detail).toMatch(/^Reading [a-z ]+ failed\. See the backend log for details\.$/)
  })
}

test('browse rejects bad requests', async ({ request }) => {
  const status = async prefix => (await request.get('/api/browse', { params: { prefix } })).status()
  expect(await status('/etc/')).toBe(400)
  expect(await status('s3://another-bucket/')).toBe(403)
})

test('history limit is bounded', async ({ request }) => {
  const res = await request.get('/api/history', { params: { path: ORDERS, limit: 1001 } })
  expect(res.status()).toBe(422)
})
