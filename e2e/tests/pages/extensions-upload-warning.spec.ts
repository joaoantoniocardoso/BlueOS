import { expect, test } from '@/fixtures/vehicle'

const warning = 'Label "links" is not valid JSON, using the default'

test('Install from file shows the label warnings of the upload', async ({ page }) => {
  await page.route('**/kraken/v2.0/extension/upload', (route) => route.fulfill({
    json: { temp_tag: 'e2e-tmp', metadata: {}, image_name: 'e2e/img', warnings: [warning] },
  }))
  await page.route('**/kraken/v2.0/extension/upload/keep-alive*', (route) => route.fulfill({ json: {} }))

  await page.goto('/tools/extensions-manager')
  await page.getByRole('tab', { name: 'Installed' }).click()
  await page.locator('.v-btn--fab:has(.mdi-plus)').click()
  await page.locator('button:has(.mdi-file-upload-outline)').first().click()
  await page.locator('input[type=file]').setInputFiles({
    name: 'ext.tar', mimeType: 'application/x-tar', buffer: Buffer.from('not a real archive'),
  })
  await page.getByRole('button', { name: 'Upload file' }).click()

  await expect(page.locator('.v-alert').filter({ hasText: warning })).toBeVisible()
})
