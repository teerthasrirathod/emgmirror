import { expect, test, type Page } from '@playwright/test'
import fs from 'node:fs'
import path from 'node:path'

// ANN-55: an upload opens on the 3D volume as soon as the scan is read; the model is added when the job finishes.
// The job API and result folder are stubbed with the public Visible Human demo shipped in public/demo.

const DEMO = path.join(import.meta.dirname, '..', 'public', 'demo', 'whole-skeleton')
const JOB = '0123456789abcdef01234567'
const running = { state: 'running', step: 'segmenting', preview: { ready: true, file: 'preview.json', url: `/results/${JOB}/`, seconds: 4 } }
const preview = { version: 1, stage: 'preview', modality: 'CT', volumes: { ct: 'ct.nii.gz' }, study: { study_date: null, series_description: 'Uploaded CT', study_hash: JOB.slice(0, 12) } }
const manifest = { ...JSON.parse(fs.readFileSync(path.join(DEMO, 'manifest.json'), 'utf8')), stage: 'complete', volumes: { ct: 'ct.nii.gz', labels: 'labels.nii.gz' } }

// requests made through the viewer's service worker would bypass the stubs
test.use({ serviceWorkers: 'block' })

async function stub(page: Page, status: Record<string, unknown>, previewDoc: Record<string, unknown> = preview, manifestDoc: Record<string, unknown> = manifest) {
  const state = { status }
  await page.route(`**/api/jobs/${JOB}`, (r) => r.fulfill({ json: state.status }))
  const files: Record<string, string> = { 'ct.nii.gz': 'ct_preview.nii.gz', 'labels.nii.gz': 'labels_preview.nii.gz', 'combined_web.glb': 'combined_web.glb' }
  await page.route((url) => url.pathname.startsWith('/r/'), (r) => {
    const name = new URL(r.request().url()).pathname.split('/').pop()!
    if (name === 'preview.json') return r.fulfill({ json: previewDoc })
    if (name === 'manifest.json') return state.status.state === 'done' ? r.fulfill({ json: manifestDoc }) : r.fulfill({ status: 404, body: '' })
    if (files[name]) return r.fulfill({ path: path.join(DEMO, files[name]) })
    return r.fulfill({ status: 404, body: '' })
  })
  await page.goto(`./?result=/r/&job=${JOB}`)
  return state
}

test('preview opens the 3D volume, then the model arrives without a reload', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  const state = await stub(page, running)
  await page.waitForFunction(() => (window as unknown as { __ctvVolume?: unknown }).__ctvVolume, null, { timeout: 60_000 })
  await expect(page.getByRole('tab', { name: '3D volume' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByText('Rendered directly from your scan')).toBeVisible()
  await page.getByRole('button', { name: 'Soft tissue' }).click()
  await page.getByRole('group', { name: 'Cut' }).getByRole('button', { name: 'Plane' }).click()
  await expect(page.getByLabel('Depth')).toBeVisible()

  await page.getByRole('tab', { name: '3D model' }).click()
  await expect(page.getByTestId('model-pending')).toContainText('3D bone model processing…')

  await page.getByRole('tab', { name: 'CT slices' }).click()
  const slices = page.getByTestId('slice-canvas').locator('canvas')
  await expect(slices).toBeVisible()
  const handle = await slices.elementHandle()

  state.status = { ...running, state: 'done', step: 'done' }
  await expect(page.getByTestId('model-pending')).toHaveCount(0, { timeout: 30_000 })
  await expect(page.getByText(/143 of 143 shown/)).toBeVisible()
  expect(await handle!.evaluate((c) => c.isConnected)).toBe(true) // the slice view was not rebuilt
  await page.getByRole('tab', { name: '3D model' }).click()
  await page.waitForFunction(() => (window as unknown as { __ctv?: unknown }).__ctv, null, { timeout: 60_000 })
  expect(errors).toEqual([])
})

test('failed segmentation keeps the volume and slices usable', async ({ page }) => {
  await stub(page, { ...running, state: 'failed', error: `Something went wrong on our side (reference ${JOB}).`, error_class: 'internal', action: 'Retry later.', retryable: true })
  await page.waitForFunction(() => (window as unknown as { __ctvVolume?: unknown }).__ctvVolume, null, { timeout: 60_000 })
  await page.getByRole('tab', { name: '3D model' }).click()
  await expect(page.getByTestId('model-pending')).toContainText('The 3D model could not be built.')
  await expect(page.getByTestId('model-pending')).toContainText('went wrong on our side')
  await expect(page.getByTestId('model-pending')).not.toContainText('thinner-slice')
  await page.getByRole('tab', { name: 'CT slices' }).click()
  await expect(page.getByTestId('slice-canvas').locator('canvas')).toBeVisible()
})

// ANN-61: a scan stored as HU + 1000 is corrected at intake; the notice shows from the preview on and stays
test('HU scale correction notice shows on the preview and the final result', async ({ page }) => {
  const notice = "This scan's intensity scale was adjusted to standard CT units."
  const state = await stub(page, running, { ...preview, warnings: [notice] }, { ...manifest, warnings: [notice] })
  await page.waitForFunction(() => (window as unknown as { __ctvVolume?: unknown }).__ctvVolume, null, { timeout: 60_000 })
  await expect(page.locator('.volume-view').getByTestId('scan-warnings')).toHaveText(notice)
  state.status = { ...running, state: 'done', step: 'done' }
  await expect(page.getByText(/143 of 143 shown/)).toBeVisible({ timeout: 30_000 })
  await expect(page.locator('.volume-view').getByTestId('scan-warnings')).toHaveText(notice)
})
