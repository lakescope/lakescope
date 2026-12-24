import { test, expect, ORDERS, BROKEN, CUSTOMERS, NO_VACUUM_BROKEN } from './fixtures.js'

const metric = page => page.getByTestId('health-last-vacuum')
const note = page => page.getByTestId('health-vacuum-note')
const open = (page, path) => page.goto(`/?${new URLSearchParams({ path })}`)

/** The color of an element, compared with the page's own red. */
async function expectNotRed(page, locator) {
  const red = await page.evaluate(() => {
    const probe = document.body.appendChild(document.createElement('span'))
    probe.style.color = 'var(--red)'
    const { color } = getComputedStyle(probe)
    probe.remove()
    return color
  })
  await expect(locator).toBeVisible()
  await expect(locator).not.toHaveCSS('color', red)
}

async function expectNoVacuum(page, value, status) {
  await expectNotRed(page, metric(page).getByText(value, { exact: true }))
  await expectNotRed(page, page.getByText(status, { exact: true }))
  await expect(metric(page)).not.toContainText('never')
  await expect(page.getByText('vacuum never run')).toHaveCount(0)
  await expect(note(page)).toHaveText('Spark does not log VACUUM on S3 by default, so it may have run.')
}

for (const [name, path] of [['', CUSTOMERS], [' and an unreadable checkpoint', NO_VACUUM_BROKEN]]) {
  test(`a table with no VACUUM in the log${name} is not reported as never vacuumed`, async ({ page }) => {
    await open(page, path)
    await expectNoVacuum(page, 'not in log', '– no vacuum in log')
  })
}

for (const [name, changes, value, status] of [
  ['the newest commits', { current_version: 5000 }, 'not in last 1000', '– no vacuum in last 1000 commits'],
  ['the commits that could be read', { commits_skipped: 1 }, 'not found', '– vacuum not found'],
]) {
  test(`a VACUUM that is not in ${name} is not reported as a problem`, async ({ page }) => {
    await page.route('**/api/health?**', async route => {
      const response = await route.fetch()
      await route.fulfill({ response, json: { ...await response.json(), ...changes } })
    })
    await open(page, CUSTOMERS)
    await expectNoVacuum(page, value, status)
  })
}

for (const [name, path] of [['', ORDERS], [' when the checkpoint is unreadable', BROKEN]]) {
  test(`a logged VACUUM is shown with its version and time${name}`, async ({ page }) => {
    await open(page, path)
    await expect(metric(page)).toContainText(/v12.*\d{2}:\d{2}/)
    await expect(page.getByText('✓ vacuum has run', { exact: true })).toBeVisible()
    await expect(note(page)).toHaveCount(0)
  })
}
