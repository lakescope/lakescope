import { test, expect, ORDERS, BROKEN, CUSTOMERS, SMALL_FILES } from './fixtures.js'

const findings = page => page.getByTestId('findings')
const open = (page, path) => page.goto(`/?${new URLSearchParams({ path })}`)

for (const [name, path] of [['healthy table', ORDERS], ['table with one small file', CUSTOMERS]]) {
  test(`a ${name} has no problems`, async ({ page }) => {
    await open(page, path)
    await expect(findings(page)).toHaveText('✓ No problems found')
    await expect(page.getByText('consider running OPTIMIZE')).toHaveCount(0)
  })
}

test('small files are explained, with a command to copy', async ({ page }) => {
  // The test page may not be on localhost or HTTPS, where browsers offer no clipboard
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.copied = text } } })
  })
  await open(page, SMALL_FILES)
  const finding = page.getByTestId('finding-small_files')
  await expect(finding).toContainText('merge 12 files into about 1.')
  await expect(finding).toContainText(`OPTIMIZE delta.\`${SMALL_FILES}\``)
  await expect(findings(page)).not.toContainText('No problems found')
  await finding.getByRole('button', { name: 'Copy command' }).click()
  await expect(finding.getByRole('button')).toHaveText('copied')
  expect(await page.evaluate(() => window.copied)).toBe(`OPTIMIZE delta.\`${SMALL_FILES}\``)
})

test('without a clipboard, the command is selected instead', async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', { value: undefined }))
  await open(page, SMALL_FILES)
  await page.getByRole('button', { name: 'Copy command' }).click()
  expect(await page.evaluate(() => getSelection().toString())).toBe(`OPTIMIZE delta.\`${SMALL_FILES}\``)
})

test('checks that could not be done are listed', async ({ page }) => {
  await open(page, BROKEN)
  await expect(page.getByTestId('not-evaluated')).toContainText('Some checks could not be done')
  await expect(page.getByTestId('not-evaluated').getByRole('listitem')).toHaveText([
    'Small files: The file sizes could not be read.',
    'Too many small partitions: The file sizes could not be read.',
    'Uneven partitions: The file sizes could not be read.',
  ])
  await expect(findings(page)).not.toContainText('No problems found')
})
