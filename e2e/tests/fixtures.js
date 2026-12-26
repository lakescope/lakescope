import { test as base, expect } from '@playwright/test'

// The sample tables, as built by backend/lakescope/sample_data/tables.py
export const ORDERS = 's3://lake/team/orders.delta'
export const BROKEN = 's3://lake/team/broken.delta'
export const CUSTOMERS = 's3://lake/raw/customers' // no VACUUM in its log
export const NO_VACUUM_BROKEN = 's3://lake/test/no-vacuum-broken.delta'
export const TYPES = 's3://lake/test/types.delta' // nested, decimal, required, generated and commented columns
export const SMALL_FILES = 's3://lake/test/small-files.delta' // 12 files that OPTIMIZE could merge
export const NO_COMMIT_INFO = 's3://lake/test/no-commit-info.delta' // v4 of 0 to 5 has no commitInfo; v3 is OPTIMIZE
export const NO_METADATA_BROKEN = 's3://lake/test/no-metadata-broken.delta' // BROKEN without v0 to v11
export const MISSING = 's3://lake/team/missing.delta'
export const LATEST = 13
export const OPERATIONS = [
  'WRITE', 'VACUUM END', 'VACUUM START', 'OPTIMIZE', ...Array(10).fill('WRITE'),
]

export const test = base.extend({
  // The page loads Google Fonts; keep the tests independent of the internet
  context: async ({ context, baseURL }, use) => {
    const { origin } = new URL(baseURL)
    await context.route(url => url.origin !== origin, route => route.abort())
    await use(context)
  },
})

/** Open the page of a table, as a link does. params are further ones, such as v and op. */
export const open = (page, path, params = {}) => page.goto(`/?${new URLSearchParams({ path, ...params })}`)

/** Let the page get the answer of an endpoint after change has worked on it. */
export const changeAnswer = (page, endpoint, change) => page.route(`**/api/${endpoint}?**`, async route => {
  const response = await route.fetch()
  await route.fulfill({ response, json: change(await response.json()) })
})

export { expect }
