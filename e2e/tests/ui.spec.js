import { test, expect, ORDERS, BROKEN, CUSTOMERS, TYPES, MISSING, LATEST } from './fixtures.js'

const timeline = page => page.getByTestId('commit-timeline')
const rows = page => timeline(page).getByTestId('commit-row')
const selectedRow = page => timeline(page).locator('[data-testid="commit-row"][aria-current="true"]')
const filterButton = (page, name) => timeline(page).getByRole('button', { name, exact: true })

async function enterPath(page, path) {
  await page.getByLabel('Table path').fill(path)
  await page.getByLabel('Table path').press('Enter')
}

async function load(page, path) {
  await page.goto('/')
  await enterPath(page, path)
}

async function loadOrders(page) {
  await load(page, ORDERS)
  await expectSelected(page, LATEST)
}

async function expectSelected(page, version) {
  await expect(page.getByTestId('commit-detail')).toContainText(`commit detailv${version}`)
  await expect(page).toHaveURL(url => url.searchParams.get('v') === String(version))
}

async function expectOnlyAnError(page) {
  await expect(page.getByTestId('error')).toContainText('Reading table info failed')
  for (const id of ['commit-timeline', 'commit-detail', 'schema', 'file-count', 'file-sizes', 'metric-total-rows']) {
    await expect(page.getByTestId(id)).toHaveCount(0)
  }
  await expect(page.getByTestId('path-bar')).not.toContainText('4 files')
}

/** True once the chart has drawn something on its canvas. */
const isDrawn = canvas => canvas.evaluate(el =>
  el.getContext('2d').getImageData(0, 0, el.width, el.height).data.some(value => value !== 0))

test('entering a path shows the table', async ({ page }) => {
  await loadOrders(page)

  await expect(page.getByTestId('path-bar')).toContainText(`v${LATEST}`)
  await expect(page.getByTestId('path-bar')).toContainText('4 files')
  await expect(page.getByTestId('metric-total-rows')).toContainText('22')
  await expect(page.getByTestId('metric-partitioned-by')).toContainText('day')

  for (const name of ['Live file count per version', 'Operations breakdown']) {
    const chart = page.getByRole('img', { name })
    await expect(chart).toBeVisible()
    await expect.poll(() => isDrawn(chart)).toBe(true)
  }
  await expect(page.getByTestId('file-sizes')).toContainText('< 1 MB100%')

  await expect(page.getByTestId('health-current-version')).toContainText(`v${LATEST}`)
  await expect(page.getByTestId('health-last-checkpoint')).toContainText('v121 version ago')
  await expect(page.getByTestId('health-last-vacuum')).toContainText('v12')
  await expect(page.getByTestId('health-last-optimize')).toContainText('v10')

  await expect(rows(page)).toHaveCount(10)
  await expect(page.getByTestId('schema')).toContainText('id')
  await expect(page.getByTestId('schema')).toContainText('long')
  await expect(page.getByTestId('schema')).toContainText('day')
  await expect(page.getByTestId('error')).toHaveCount(0)
})

test('three pages opened at once all load', async ({ context }) => {
  const pages = await Promise.all([ORDERS, ORDERS, BROKEN].map(async path => {
    const page = await context.newPage()
    await page.goto(`/?${new URLSearchParams({ path })}`)
    return page
  }))
  for (const page of pages) {
    await expect(page.getByTestId('path-bar')).toContainText(`v${LATEST}`)
    await expect(page.getByTestId('health-current-version')).toContainText(`v${LATEST}`)
    await expectSelected(page, LATEST)
    await expect(page.getByTestId('schema')).toContainText('day')
    await expect(page.getByTestId('error')).toHaveCount(0)
  }
})

test('the schema panel shows types, badges and comments without cutting them off', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 })
  await load(page, TYPES)
  const schema = page.getByTestId('schema')
  const column = name => schema.getByTestId('schema-column').filter({ has: page.getByText(name, { exact: true }) })

  await expect(column('amount').getByTestId('column-type')).toHaveText('decimal(18,2)')
  await expect(column('tags').getByTestId('column-type')).toHaveText('array<string>')
  await expect(column('counters').getByTestId('column-type')).toHaveText('map<string,long>')
  await expect(column('id').getByTestId('column-comment')).toHaveText('Order number, unique per shop')
  await expect(column('day').getByTestId('column-badge')).toHaveText(['PARTITION', 'NOT NULL'])

  const address = column('shipping_address')
  await expect(address.getByTestId('column-type')).toHaveText(
    'struct<city:string,zip:string not null,`geo point`:struct<latitude:double,longitude:double>>')
  await expect(address.getByTestId('column-badge')).toHaveText(['GENERATED', 'NOT NULL'])
  // Comments come from the table, so HTML in them stays text
  await expect(address.getByTestId('column-comment')).toContainText('<b>Not</b>')

  const outside = await schema.evaluate(panel => {
    const { left, right } = panel.getBoundingClientRect()
    // Text can stick out of an element that itself fits, so measure the text
    const texts = document.createTreeWalker(panel, NodeFilter.SHOW_TEXT)
    const found = left < 0 || right > window.innerWidth ? ['the panel itself'] : []
    while (texts.nextNode()) {
      const range = document.createRange()
      range.selectNodeContents(texts.currentNode)
      const box = range.getBoundingClientRect()
      if (box.left < left || box.right > right) found.push(texts.currentNode.data)
    }
    return found
  })
  expect(outside).toEqual([])
})

test('a table can be loaded from the S3 browser', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('button', { name: 'browse' }).click()
  const browser = page.getByTestId('s3-browser')
  await browser.getByLabel('Bucket prefix').fill('s3://lake/')
  await browser.getByRole('button', { name: 'go', exact: true }).click()
  // Row names start with an icon, unlike the breadcrumbs
  await browser.getByRole('button', { name: /^\S+ ?team$/ }).click()
  await expect(browser.getByRole('button', { name: /broken\.delta$/ })).toBeVisible()
  await browser.getByRole('button', { name: /orders\.delta$/ }).click()

  await expectSelected(page, LATEST)
  await expect(page.getByTestId('metric-total-rows')).toContainText('22')
  await expect(page.getByLabel('Table path')).toHaveValue(/^s3:\/\/lake\/team\/orders\.delta\/?$/)
})

async function browse(page, prefix) {
  await page.goto('/')
  await page.getByRole('button', { name: 'browse' }).click()
  const browser = page.getByTestId('s3-browser')
  await browser.getByLabel('Bucket prefix').fill(prefix)
  await browser.getByRole('button', { name: 'go', exact: true }).click()
  return browser
}

test('a table without the .delta suffix can be loaded from the S3 browser', async ({ page }) => {
  const browser = await browse(page, 's3://lake/raw/')
  await browser.getByRole('button', { name: /^△ ?customers$/ }).click()
  await expectSelected(page, 0)
  await expect(page.getByTestId('metric-total-rows')).toContainText('3')
})

test('browsing into a table offers to load it', async ({ page }) => {
  const browser = await browse(page, CUSTOMERS)
  await expect(browser.getByRole('button', { name: /_delta_log/ })).toHaveCount(0)
  await expect(browser).not.toContainText('no tables found here')
  await browser.getByRole('button', { name: /load this table$/ }).click()
  await expectSelected(page, 0)
  await expect(page.getByLabel('Table path')).toHaveValue(`${CUSTOMERS}/`)
})

test('the S3 browser says when the list is incomplete', async ({ page }) => {
  await page.route('**/api/browse?**', async route => {
    const response = await route.fetch()
    await route.fulfill({ response, json: { ...await response.json(), tables: [], dirs: [], truncated: true } })
  })
  const browser = await browse(page, 's3://lake/raw/')
  await expect(browser.getByTestId('browse-truncated')).toContainText('Enter a more specific prefix')
  await expect(browser).not.toContainText('no tables found here')
})

test('selecting a commit shows its details', async ({ page }) => {
  await loadOrders(page)
  await rows(page).filter({ hasText: 'OPTIMIZE' }).click()
  await expectSelected(page, 10)
  await expect(page.getByTestId('commit-detail')).toContainText('OPTIMIZE')
  await expect(selectedRow(page)).toContainText('v10')
})

test('the timeline can be filtered by operation', async ({ page }) => {
  await loadOrders(page)
  await filterButton(page, 'vacuum end').click()
  await expect(rows(page)).toHaveCount(1)
  await expect(rows(page)).toContainText('v12')
  await expect(page).toHaveURL(url => url.searchParams.get('op') === 'VACUUM END')

  await filterButton(page, 'merge').click()
  await expect(rows(page)).toHaveCount(0)
  await expect(timeline(page)).toContainText('no commits match filter')

  await filterButton(page, 'all').click()
  await expect(rows(page)).toHaveCount(10)
})

for (const [name, total, shown] of [['unknown', null, '—'], ['zero', 0, '0']]) {
  test(`a total row count that is ${name} is shown as ${shown}`, async ({ page }) => {
    await page.route('**/api/info?**', async route => {
      const response = await route.fetch()
      await route.fulfill({ response, json: { ...await response.json(), total_rows: total } })
    })
    await loadOrders(page)
    await expect(page.getByTestId('metric-total-rows').getByText(shown, { exact: true })).toBeVisible()
  })
}

test('the timeline has pages', async ({ page }) => {
  await loadOrders(page)
  await expect(timeline(page)).toContainText('1 / 2')
  await expect(rows(page).first()).toContainText('v13')

  await timeline(page).getByRole('button', { name: 'next' }).click()
  await expect(timeline(page)).toContainText('2 / 2')
  await expect(rows(page)).toHaveCount(4)
  await expect(rows(page).last()).toContainText('v0')

  await timeline(page).getByRole('button', { name: 'prev' }).click()
  await expect(timeline(page)).toContainText('1 / 2')
  await expect(rows(page).first()).toContainText('v13')
})

test('a link restores the table, commit and filter, also after a reload', async ({ page }) => {
  const expectRestored = async () => {
    await expectSelected(page, 7)
    await expect(page.getByLabel('Table path')).toHaveValue(ORDERS)
    await expect(filterButton(page, 'write')).toHaveAttribute('aria-pressed', 'true')
    await expect(timeline(page)).toContainText('11 commits')
    await expect(page).toHaveURL(url =>
      url.searchParams.get('path') === ORDERS && url.searchParams.get('op') === 'WRITE')
  }
  await page.goto(`/?${new URLSearchParams({ path: ORDERS, v: '7', op: 'WRITE' })}`)
  await expectRestored()
  await page.reload()
  await expectRestored()
})

for (const slow of ['history', 'info']) {
  test(`a commit link opens the page with that commit when ${slow} arrives last`, async ({ page }) => {
    await page.route(`**/api/${slow}?**`, async route => {
      await new Promise(resolve => setTimeout(resolve, 800))
      await route.continue()
    })
    await page.goto(`/?${new URLSearchParams({ path: ORDERS, v: '2' })}`)
    await expect(selectedRow(page)).toContainText('v2')
    await expect(timeline(page)).toContainText('2 / 2')
  })
}

for (const v of ['abc', '', '-1', '1.5', '1e1']) {
  test(`an invalid version in a link is ignored: "${v}"`, async ({ page }) => {
    await page.goto(`/?${new URLSearchParams({ path: ORDERS, v })}`)
    await expectSelected(page, LATEST)
  })
}

test('a link to commit 0 works', async ({ page }) => {
  await page.goto(`/?${new URLSearchParams({ path: ORDERS, v: '0' })}`)
  await expectSelected(page, 0)
})

test('a link to a commit that is not in the history says so', async ({ page }) => {
  await page.goto(`/?${new URLSearchParams({ path: ORDERS, v: '999' })}`)
  await expect(page.getByTestId('commit-detail')).toContainText('v999 is not in the loaded history (v0 to v13)')
})

test('a refresh keeps the current timeline page', async ({ page }) => {
  await loadOrders(page)
  await timeline(page).getByRole('button', { name: 'next' }).click()
  await expect(timeline(page)).toContainText('2 / 2')
  const refreshed = page.waitForResponse(res => res.url().includes('/api/history'))
  await page.getByRole('button', { name: 'refresh' }).click()
  await refreshed
  await expect(page.getByRole('button', { name: 'refresh' })).toBeEnabled()
  await expect(timeline(page)).toContainText('2 / 2')
})

test('j and k move between commits', async ({ page }) => {
  await loadOrders(page)
  // Shortcuts are ignored while an input has focus
  await page.getByLabel('Table path').blur()
  await page.keyboard.press('j')
  await expectSelected(page, 12)
  await page.keyboard.press('j')
  await expectSelected(page, 11)
  await page.keyboard.press('k')
  await expectSelected(page, 12)
})

test('? opens the shortcuts and Esc closes them', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByLabel('Table path')).toBeVisible()
  const shortcuts = page.getByRole('dialog', { name: 'Keyboard shortcuts' })
  await page.keyboard.press('?')
  await expect(shortcuts).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(shortcuts).toHaveCount(0)
})

test('a table with an unreadable checkpoint is usable without file statistics', async ({ page }) => {
  await load(page, BROKEN)
  await expectSelected(page, LATEST)
  await expect(page.getByTestId('metric-total-rows')).toContainText('—')
  await expect(page.getByTestId('path-bar')).not.toContainText('files')
  await expect(page.getByTestId('health-last-checkpoint')).toContainText('v121 version ago')
  await expect(page.getByTestId('health-last-optimize')).toContainText('v10')
  await expect(page.getByTestId('schema')).toContainText('long')
  await expect(page.getByTestId('error')).toHaveCount(0)

  await expect(rows(page)).toHaveCount(10)
  await rows(page).filter({ hasText: 'OPTIMIZE' }).click()
  await expectSelected(page, 10)
})

for (const [name, checkpoint, metric, status] of [
  ['within the interval', [50, 5, 5, true], 'v505 versions ago', '✓ checkpoints healthy'],
  ['past the interval', [50, 6, 5, true], 'v506 versions ago', '⚑ checkpoint lag'],
  ['missing in a new table', [null, 57, 100, true], 'none57 commits', '✓ no checkpoint due yet'],
  ['missing for too long', [null, 101, 100, true], 'none101 commits', '⚑ checkpoint lag'],
  ['unknown', [null, null, 100, false], 'unknown', '⚑ checkpoint unknown'],
]) {
  test(`the health panel shows a checkpoint that is ${name}`, async ({ page }) => {
    const [last_checkpoint_version, versions_since_checkpoint, checkpoint_interval, checkpoint_known] = checkpoint
    await page.route('**/api/health?**', async route => {
      const response = await route.fetch()
      await route.fulfill({ response, json: {
        ...await response.json(),
        last_checkpoint_version, versions_since_checkpoint, checkpoint_interval, checkpoint_known,
      } })
    })
    await loadOrders(page)
    await expect(page.getByTestId('health-last-checkpoint')).toContainText(metric)
    await expect(page.getByText(status)).toBeVisible()
  })
}

test('a missing table shows an error', async ({ page }) => {
  await load(page, MISSING)
  await expectOnlyAnError(page)
})

test('a missing table does not show the table loaded before it', async ({ page }) => {
  await loadOrders(page)
  await enterPath(page, MISSING)
  await expectOnlyAnError(page)
})

test('a failed refresh does not show the old data', async ({ page }) => {
  await loadOrders(page)
  await page.route('**/api/**', route => route.fulfill({ status: 500, body: 'Reading table info failed' }))
  await page.getByRole('button', { name: 'refresh' }).click()
  await expectOnlyAnError(page)
})

test('a slow response for the previous table is ignored', async ({ page }) => {
  let release
  const released = new Promise(resolve => { release = resolve })
  await page.route(url => url.pathname === '/api/schema' && url.searchParams.get('path') === ORDERS, async route => {
    await released
    await route.fulfill({ json: [{ name: 'previous_table', type: 'string', nullable: true }] })
  })
  await loadOrders(page)
  await enterPath(page, BROKEN)
  await expect(page.getByTestId('schema')).toContainText('long')

  const late = page.waitForResponse(res => res.url().includes('/api/schema'))
  release()
  await (await late).finished()
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 100))) // time to render it
  await expect(page.getByTestId('schema')).toContainText('long')
  await expect(page.getByTestId('schema')).not.toContainText('previous_table')
})
