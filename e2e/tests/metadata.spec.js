import { test, expect, open, BROKEN, NO_METADATA_BROKEN, LATEST } from './fixtures.js'

const REASON = 'Commit 11 is not in the log, so the current table metadata cannot be determined.'

test('metadata that cannot be determined is shown as unknown', async ({ page }) => {
  await open(page, NO_METADATA_BROKEN)
  await expect(page.getByTestId('metadata-unknown')).toContainText(REASON)
  await expect(page.getByTestId('metric-partitioned-by')).toContainText('unknown')
  await expect(page.getByTestId('metric-partitioned-by')).not.toContainText('none')
  await expect(page.getByTestId('schema')).toContainText(`The columns are unknown. ${REASON}`)
  await expect(page.getByTestId('schema')).not.toContainText('500')
  await expect(page.getByTestId('schema-column')).toHaveCount(0)

  await expect(page.getByTestId('health-last-checkpoint')).toContainText('v121 version ago')
  await expect(page.getByText('checkpoint interval unknown')).toBeVisible()
  await expect(page.getByText('checkpoint lag', { exact: false }).filter({ hasText: '⚑' })).toHaveCount(0)
  await expect(page.getByTestId('not-evaluated')).toContainText("Checkpoint lag: The table's checkpoint interval is unknown.")

  // The rest of the page still works
  await expect(page.getByTestId('error')).toHaveCount(0)
  await expect(page.getByTestId('commit-detail')).toContainText(`v${LATEST}`)
})

test('metadata from the JSON log is shown without a warning', async ({ page }) => {
  await open(page, BROKEN)
  await expect(page.getByTestId('metric-partitioned-by')).toContainText('day')
  await expect(page.getByTestId('schema-column')).toHaveCount(2)
  await expect(page.getByTestId('metadata-unknown')).toHaveCount(0)
})
