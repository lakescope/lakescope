import { test, expect, ORDERS, NO_COMMIT_INFO } from './fixtures.js'

const open = (page, path) => page.goto(`/?${new URLSearchParams({ path })}`)
const rows = page => page.getByTestId('commit-row')

test('a commit without information is shown as unknown, and all versions are right', async ({ page }) => {
  await open(page, NO_COMMIT_INFO)
  await expect(rows(page)).toHaveText([/^v5.*WRITE/, /^v4—.*UNKNOWN/, /^v3.*OPTIMIZE/, /^v2.*WRITE/, /^v1.*WRITE/, /^v0.*WRITE/])

  await rows(page).nth(1).click()
  await expect(page.getByTestId('commit-detail')).toContainText('The log has no information about this commit')

  await expect(page.getByTestId('health-last-optimize')).toContainText('v3')
  await expect(page.getByTestId('health-last-vacuum')).toContainText('not found')
  await expect(page.getByText('1 commit does not say what it did, so results may be out of date')).toBeVisible()
})

test('the filter keeps the versions of a table with an unknown commit', async ({ page }) => {
  await open(page, NO_COMMIT_INFO)
  await page.getByTestId('commit-timeline').getByRole('button', { name: 'optimize', exact: true }).click()
  await expect(rows(page)).toHaveText([/^v3/])
})

test('freshness is unknown if the newest commit does not say what it did', async ({ page }) => {
  await page.route('**/api/history?**', async route => {
    const response = await route.fetch()
    const [newest, ...older] = await response.json()
    await route.fulfill({ response, json: [{ ...newest, operation: 'UNKNOWN', timestamp: null }, ...older] })
  })
  await open(page, ORDERS)
  await expect(rows(page).first()).toContainText('UNKNOWN')
  await expect(page.getByTestId('metric-data-freshness')).toContainText('—')
})
