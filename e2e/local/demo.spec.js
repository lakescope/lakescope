import { test, expect, LATEST } from '../tests/fixtures.js'

/** The folder with the demo tables, as the API reports it. */
async function demoFolder(request) {
  return (await (await request.get('/api/browse')).json()).prefix
}

test('the demo table fills every panel', async ({ page, request }) => {
  const orders = `${await demoFolder(request)}team/orders.delta`
  await page.goto(`/?${new URLSearchParams({ path: orders })}`)

  await expect(page.getByLabel('Table path')).toHaveValue(orders)
  await expect(page.getByTestId('path-bar')).toContainText('4 files')
  await expect(page.getByTestId('metric-total-rows')).toContainText('22')
  await expect(page.getByTestId('commit-detail')).toContainText(`commit detailv${LATEST}`)
  await expect(page.getByTestId('schema')).toContainText('day')
  await expect(page.getByTestId('file-sizes')).toContainText('< 1 MB100%')
  await expect(page.getByTestId('health-last-checkpoint')).toContainText('v121 version ago')
  await expect(page.getByTestId('error')).toHaveCount(0)
})

test('the browser lists the other local tables and stays in the opened folder', async ({ page, request }) => {
  const root = await demoFolder(request)
  await page.goto(`/?${new URLSearchParams({ path: `${root}team/orders.delta` })}`)
  await expect(page.getByTestId('commit-detail')).toBeVisible()

  await page.getByRole('button', { name: 'browse' }).click()
  const browser = page.getByTestId('s3-browser')
  const up = browser.getByRole('button', { name: /\.\.$/ })
  await expect(browser.getByLabel('Bucket prefix')).toHaveValue(root)
  await expect(up).toHaveCount(0)

  await browser.getByRole('button', { name: /^\S+ ?raw$/ }).click()
  await expect(up).toBeVisible()
  await browser.getByRole('button', { name: /customers$/ }).click()
  await expect(page.getByTestId('metric-total-rows')).toContainText('3')
  await expect(page.getByLabel('Table path')).toHaveValue(/raw\/customers\/?$/)

  await up.click()
  await expect(up).toHaveCount(0)
})

test('a problem of a local table is explained, with a command for its path', async ({ page, request }) => {
  const path = `${await demoFolder(request)}test/small-files.delta`
  await page.goto(`/?${new URLSearchParams({ path })}`)
  await expect(page.getByTestId('finding-small_files')).toContainText('merge 12 files into about 1.')
  await expect(page.getByTestId('finding-small_files')).toContainText(`OPTIMIZE delta.\`${path}\``)
})
