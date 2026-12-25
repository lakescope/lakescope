import { test, expect, ORDERS, BROKEN } from './fixtures.js'

const open = (page, path) => page.goto(`/?${new URLSearchParams({ path })}`)
const fileCountChart = page => page.getByRole('img', { name: 'Live file count per version' })
const commit = (version, operation, added = null, removed = null, parameters = {}) =>
  ({ version, operation, num_added_files: added, num_removed_files: removed, parameters })

test('the file count follows writes and OPTIMIZE', async ({ page }) => {
  await open(page, ORDERS)
  const counts = [2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 2, 2, 2, 4]
  await expect(fileCountChart(page)).toHaveText(counts.map((count, v) => `v${v}: ${count}`).join(', '))
})

test('an unknown file count is not shown as 0', async ({ page }) => {
  await open(page, BROKEN)
  await expect(page.getByTestId('file-count')).toContainText('file count is not available for this table')
  await expect(fileCountChart(page)).toHaveCount(0)
})

// The table now has 4 files; the newest commit added 1, so there were 3 after commit 1
for (const [name, commit1, expected] of [
  ['a Spark append without a removed count', commit(1, 'WRITE', 1, null, { mode: 'Append' }), 'v0: 2, v1: 3, v2: 4'],
  ['a commit without file metrics', commit(1, 'WRITE'), 'v0: unknown, v1: 3, v2: 4'],
  ['a commit that was not read', commit(1, 'NOT READ'), 'v0: unknown, v1: 3, v2: 4'],
  ['a commit without information', commit(1, 'UNKNOWN'), 'v0: unknown, v1: 3, v2: 4'],
  ['an overwrite without a removed count', commit(1, 'WRITE', 3, null, { mode: 'Overwrite' }), 'v0: unknown, v1: 3, v2: 4'],
]) {
  test(`file counts before ${name}`, async ({ page }) => {
    await page.route('**/api/history?**', route =>
      route.fulfill({ json: [commit(2, 'WRITE', 1, 0), commit1, commit(0, 'WRITE', 2, 0)] }))
    await open(page, ORDERS)
    await expect(fileCountChart(page)).toHaveText(expected)
  })
}

test('operations are drawn in the colors of the legend', async ({ page }) => {
  await open(page, ORDERS)
  const chart = page.getByRole('img', { name: 'Operations breakdown' })
  /** Hues drawn on the canvas, ignoring blended edge pixels. */
  const drawn = () => chart.evaluate(canvas => {
    const { data } = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height)
    const pixels = { blue: 0, amber: 0, black: 0 }
    for (let i = 0; i < data.length; i += 4) {
      const [r, g, b, alpha] = data.slice(i, i + 4)
      if (alpha < 100) continue
      if (r + g + b < 30) pixels.black++
      else if (b > r + 100) pixels.blue++ // WRITE
      else if (r > b + 100) pixels.amber++ // OPTIMIZE
    }
    return { blue: pixels.blue > 100, amber: pixels.amber > 100, black: pixels.black > 0 }
  })
  await expect.poll(drawn).toEqual({ blue: true, amber: true, black: false })
})

// Commits and grid days must use the same clock, whatever the browser's time zone
for (const [timezoneId, now] of [
  ['UTC', '2026-07-15T12:00:00Z'],
  ['Europe/Berlin', '2026-07-15T12:00:00Z'],
  ['Asia/Tokyo', '2026-07-15T12:00:00Z'],
  ['America/New_York', '2026-07-15T02:00:00Z'], // still the day before in New York
]) {
  test.describe(timezoneId, () => {
    test.use({ timezoneId })

    test('the heatmap shows a commit made just now', async ({ page }) => {
      await page.clock.setFixedTime(new Date(now))
      await page.route('**/api/history?**', route =>
        route.fulfill({ json: [{ ...commit(0, 'WRITE', 4, 0), timestamp: Date.parse(now) }] }))
      await open(page, ORDERS)
      const days = page.getByTestId('heatmap-day')
      await expect(days.last()).toHaveAttribute('data-date', '2026-07-15')
      await expect(days.last()).toHaveCSS('background-color', 'rgba(45, 212, 191, 0.2)')
      const dates = await days.evaluateAll(cells => cells.map(cell => cell.dataset.date))
      expect(new Set(dates).size).toBe(dates.length)
    })
  })
}
