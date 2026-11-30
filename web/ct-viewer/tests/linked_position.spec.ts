import { expect, test, type Page, type Route } from '@playwright/test'
import path from 'node:path'
import zlib from 'node:zlib'
import { lpsToGltf, lpsToIndex, lpsToRas, type Grid, type Vec3 } from '../src/lib/coords'

// ANN-28: the 3D model, the CT slices and the 3D volume share one physical position (LPS mm).
// The result folder is stubbed with a small synthetic CT (NIfTI generated here) and a tiny GLB box placed at a
// known LPS position, so the expected coordinates are exact. No patient data.

const OUT = path.join(import.meta.dirname, '..', '..', '..', 'docs', 'ct_platform', 'results', 'img')
const SHOTS = !!process.env.SCREENSHOTS

test.use({ serviceWorkers: 'block', viewport: { width: 1280, height: 800 } })

const LPS_TO_GLTF = [
  [0.001, 0, 0, 0],
  [0, 0, 0.001, 0],
  [0, -0.001, 0, 0],
  [0, 0, 0, 1],
]

// CT grid: 40 x 48 x 56 voxels of 2 x 2 x 2.5 mm, stored in RAS order (NIfTI sform = diag(spacing) + origin)
const DIMS: Vec3 = [40, 48, 56]
const SPACING: Vec3 = [2, 2, 2.5]
const ORIGIN_RAS: Vec3 = [-39, -47, -68.75]
// the same grid as SimpleITK / intake record it (LPS): RAS x, y flipped
const GRID: Grid = { dims: DIMS, spacing: SPACING, origin: [39, 47, -68.75], direction: [-1, 0, 0, 0, -1, 0, 0, 0, 1] }
// the box mesh in LPS mm (inside the CT field of view)
const BOX = { min: [-20, -25, -40] as Vec3, max: [16, 25, 40] as Vec3 }

function nifti(datatype: 2 | 4, value: (x: number, y: number, z: number) => number): Buffer {
  const [nx, ny, nz] = DIMS
  const bytes = datatype === 4 ? 2 : 1
  const hdr = Buffer.alloc(352)
  hdr.writeInt32LE(348, 0)
  ;[3, nx, ny, nz, 1, 1, 1, 1].forEach((v, i) => hdr.writeInt16LE(v, 40 + i * 2))
  hdr.writeInt16LE(datatype, 70)
  hdr.writeInt16LE(bytes * 8, 72)
  ;[1, ...SPACING, 1, 1, 1, 1].forEach((v, i) => hdr.writeFloatLE(v, 76 + i * 4))
  hdr.writeFloatLE(352, 108)
  hdr.writeFloatLE(1, 112)
  hdr.writeUInt8(2, 123) // mm
  hdr.writeInt16LE(1, 254) // sform_code
  ;[SPACING[0], 0, 0, ORIGIN_RAS[0]].forEach((v, i) => hdr.writeFloatLE(v, 280 + i * 4))
  ;[0, SPACING[1], 0, ORIGIN_RAS[1]].forEach((v, i) => hdr.writeFloatLE(v, 296 + i * 4))
  ;[0, 0, SPACING[2], ORIGIN_RAS[2]].forEach((v, i) => hdr.writeFloatLE(v, 312 + i * 4))
  hdr.write('n+1\0', 344, 'latin1')
  const data = Buffer.alloc(nx * ny * nz * bytes)
  let k = 0
  for (let z = 0; z < nz; z++)
    for (let y = 0; y < ny; y++)
      for (let x = 0; x < nx; x++) {
        const v = value(x, y, z)
        if (bytes === 2) data.writeInt16LE(v, 2 * k++)
        else data.writeUInt8(v, k++)
      }
  return zlib.gzipSync(Buffer.concat([hdr, data]))
}

/** LPS mm of a voxel of the synthetic grid */
const voxLps = (x: number, y: number, z: number): Vec3 => [-(ORIGIN_RAS[0] + x * SPACING[0]), -(ORIGIN_RAS[1] + y * SPACING[1]), ORIGIN_RAS[2] + z * SPACING[2]]
const inBox = (p: Vec3) => p.every((v, a) => v >= BOX.min[a] && v <= BOX.max[a])
const CT = nifti(4, (x, y, z) => {
  const p = voxLps(x, y, z)
  return inBox(p) ? 900 : Math.hypot(p[0] / 36, p[1] / 44, p[2] / 66) < 1 ? 40 : -1000
})
const LABELS = nifti(2, (x, y, z) => (inBox(voxLps(x, y, z)) ? 1 : 0))

/** A GLB with one box mesh named "block", vertices in glTF metres (lps_to_gltf applied to the LPS box). */
function boxGlb(): Buffer {
  const corners: Vec3[] = []
  for (let i = 0; i < 8; i++) corners.push([i & 1 ? BOX.max[0] : BOX.min[0], i & 2 ? BOX.max[1] : BOX.min[1], i & 4 ? BOX.max[2] : BOX.min[2]])
  const pos = new Float32Array(corners.flatMap((c) => lpsToGltf(LPS_TO_GLTF, c)))
  // two triangles per face; the engine draws both sides for picking
  const idx = new Uint16Array([0, 1, 3, 0, 3, 2, 4, 6, 7, 4, 7, 5, 0, 4, 5, 0, 5, 1, 2, 3, 7, 2, 7, 6, 0, 2, 6, 0, 6, 4, 1, 5, 7, 1, 7, 3])
  const min = [0, 1, 2].map((a) => Math.min(...[...Array(8)].map((_, i) => pos[i * 3 + a])))
  const max = [0, 1, 2].map((a) => Math.max(...[...Array(8)].map((_, i) => pos[i * 3 + a])))
  const bin = Buffer.concat([Buffer.from(pos.buffer), Buffer.from(idx.buffer)])
  const json = {
    asset: { version: '2.0' },
    scene: 0,
    scenes: [{ nodes: [0] }],
    nodes: [{ name: 'block', mesh: 0 }],
    meshes: [{ name: 'block', primitives: [{ attributes: { POSITION: 0 }, indices: 1 }] }],
    buffers: [{ byteLength: bin.length }],
    bufferViews: [
      { buffer: 0, byteOffset: 0, byteLength: pos.byteLength, target: 34962 },
      { buffer: 0, byteOffset: pos.byteLength, byteLength: idx.byteLength, target: 34963 },
    ],
    accessors: [
      { bufferView: 0, componentType: 5126, count: 8, type: 'VEC3', min, max },
      { bufferView: 1, componentType: 5123, count: idx.length, type: 'SCALAR' },
    ],
  }
  const pad = (b: Buffer, fill: number) => Buffer.concat([b, Buffer.alloc((4 - (b.length % 4)) % 4, fill)])
  const j = pad(Buffer.from(JSON.stringify(json)), 0x20)
  const b = pad(bin, 0)
  const head = Buffer.alloc(12)
  head.writeUInt32LE(0x46546c67, 0)
  head.writeUInt32LE(2, 4)
  head.writeUInt32LE(12 + 8 + j.length + 8 + b.length, 8)
  const chunk = (data: Buffer, type: number) => {
    const h = Buffer.alloc(8)
    h.writeUInt32LE(data.length, 0)
    h.writeUInt32LE(type, 4)
    return Buffer.concat([h, data])
  }
  return Buffer.concat([head, chunk(j, 0x4e4f534a), chunk(b, 0x004e4942)])
}
const GLB = boxGlb()

const INTAKE = {
  adapter: 'simpleitk-volume',
  dimensions_xyz: DIMS,
  spacing_mm_xyz: SPACING,
  origin_mm: GRID.origin,
  direction: GRID.direction,
  canonical_dimensions_xyz: DIMS,
  canonical_spacing_mm_xyz: SPACING,
  canonical_origin_mm: GRID.origin,
  canonical_direction: GRID.direction,
}

function manifest(intake: object) {
  return {
    version: 1,
    units: 'm',
    axes: 'glTF (+Y up, from patient LPS)',
    lps_to_gltf: LPS_TO_GLTF,
    stage: 'complete',
    modality: 'CT',
    structures: [{ id: 'block', name: 'Test block', label: 1, display: { system: 'skeleton', material: 'bone' }, rgb: [230, 220, 200], files: {} }],
    combined: { web: 'combined_web.glb' },
    volumes: { ct: 'ct.nii.gz', labels: 'labels.nii.gz' },
    intake,
    study: { study_date: null, series_description: 'Synthetic test block', study_hash: 'synthetic000' },
  }
}

async function open(page: Page, intake: object = INTAKE) {
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.route((url) => url.pathname.startsWith('/r/'), (r: Route) => {
    const name = new URL(r.request().url()).pathname.split('/').pop()!
    if (name === 'manifest.json') return r.fulfill({ json: manifest(intake) })
    if (name === 'ct.nii.gz') return r.fulfill({ body: CT, contentType: 'application/octet-stream' })
    if (name === 'labels.nii.gz') return r.fulfill({ body: LABELS, contentType: 'application/octet-stream' })
    if (name === 'combined_web.glb') return r.fulfill({ body: GLB, contentType: 'model/gltf-binary' })
    return r.fulfill({ status: 404, body: '' })
  })
  await page.goto('./?result=/r/')
  await page.waitForFunction(() => (window as unknown as { __ctv?: unknown }).__ctv, null, { timeout: 60_000 })
  return errors
}

const link = (page: Page) => page.evaluate(() => (window as unknown as { __ctvLink: { enabled: boolean; lps: Vec3 | null; source: string | null; gltf: Vec3 | null; voxel: { ijk: Vec3; inside: boolean } | null } }).__ctvLink)
const sliceCrosshair = (page: Page) => page.evaluate(() => (window as unknown as { __ctvSliceCrosshair?: () => Vec3 }).__ctvSliceCrosshair?.() ?? null)
const dist = (a: Vec3, b: Vec3) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])
const fmt = (p: Vec3) => p.map((v) => { const r = Math.round(v * 10) / 10; return (r === 0 ? 0 : r).toFixed(1) }).join(', ')

/** Colour of the model canvas at a CSS pixel. */
async function modelPixel(page: Page, x: number, y: number): Promise<number[]> {
  return page.evaluate(([x, y]) => {
    const c = document.querySelector('[data-testid="model-canvas"] canvas') as HTMLCanvasElement
    const s = c.width / c.clientWidth
    const o = document.createElement('canvas')
    o.width = c.width
    o.height = c.height
    const g = o.getContext('2d')!
    g.drawImage(c, 0, 0)
    return [...g.getImageData(Math.round(x * s), Math.round(y * s), 1, 1).data]
  }, [x, y])
}

test('a click on the 3D model moves the slice crosshair (and the volume crosshair) to the same LPS point', async ({ page }) => {
  const errors = await open(page)
  await expect(page.getByTestId('model-canvas').getByTestId('link-readout')).toContainText('Click the 3D model or the slices')

  // the anterior view looks at the box's front face (LPS y = -25 mm)
  const canvas = page.getByTestId('model-canvas').locator('canvas')
  const box = (await canvas.boundingBox())!
  await canvas.click({ position: { x: box.width / 2 + 20, y: box.height / 2 - 30 } })
  await expect.poll(async () => (await link(page)).source).toBe('model')
  const l = await link(page)
  const lps = l.lps!
  expect(lps[1]).toBeCloseTo(BOX.min[1], 1) // on the front face
  expect(lps[0]).toBeGreaterThan(BOX.min[0])
  expect(lps[0]).toBeLessThan(BOX.max[0])
  expect(lps[2]).toBeGreaterThan(BOX.min[2])
  expect(lps[2]).toBeLessThan(BOX.max[2])
  // glTF point back through the transform: the stored LPS maps to the marker position
  expect(dist(lpsToGltf(LPS_TO_GLTF, lps), l.gltf!)).toBeLessThan(1e-9)

  // readout: LPS mm to 1 decimal and the voxel index in the recorded CT grid
  const expected = lpsToIndex(GRID, lps)
  expect(expected.inside).toBe(true)
  expect(l.voxel).toEqual(expected)
  await expect(page.getByTestId('model-canvas').getByTestId('link-lps')).toHaveText(fmt(lps))
  await expect(page.getByTestId('model-canvas').getByTestId('link-voxel')).toHaveText(expected.ijk.join(', '))

  // the marker is drawn where the point projects
  const marker = await page.evaluate(() => (window as unknown as { __ctvModelMarker?: { x: number; y: number } }).__ctvModelMarker)
  expect(marker).toBeTruthy()
  const px = await modelPixel(page, marker!.x, marker!.y)
  expect(px[2]).toBeGreaterThan(200) // cyan marker (0x19d3ff)
  expect(px[0]).toBeLessThan(90)

  // switch to the slices: the crosshair is at the same physical point (NiiVue RAS = LPS with x, y flipped)
  await page.getByRole('tab', { name: 'CT slices' }).click()
  await expect(page.getByText('Loading CT slices…')).toBeHidden({ timeout: 60_000 })
  await expect.poll(() => sliceCrosshair(page)).not.toBeNull()
  await expect.poll(async () => dist((await sliceCrosshair(page))!, lps)).toBeLessThan(0.01)
  await expect(page.locator('.slice-view').getByTestId('link-lps')).toHaveText(fmt(lps))

  // the 3D volume shows NiiVue's render crosshair at the point
  await page.getByRole('tab', { name: '3D volume' }).click()
  await page.waitForFunction(() => (window as unknown as { __ctvVolume?: unknown }).__ctvVolume, null, { timeout: 60_000 })
  await expect.poll(async () => {
    const v = await page.evaluate(() => (window as unknown as { __ctvVolumeCrosshair?: Vec3 | null }).__ctvVolumeCrosshair ?? null)
    return v ? dist(v, lps) : Infinity
  }).toBeLessThan(0.01)
  expect(errors).toEqual([])
})

test('moving the slice crosshair (Point mode) puts the 3D marker at the same LPS point', async ({ page }) => {
  const errors = await open(page)
  await page.getByRole('tab', { name: 'CT slices' }).click()
  await expect(page.getByText('Loading CT slices…')).toBeHidden({ timeout: 60_000 })
  await expect.poll(() => sliceCrosshair(page)).not.toBeNull()
  await page.locator('.slice-view').getByRole('button', { name: 'Axial' }).click()
  await page.locator('.slice-view').getByRole('button', { name: 'Point' }).click()
  const canvas = page.getByTestId('slice-canvas').locator('canvas')
  const box = (await canvas.boundingBox())!
  const before = (await sliceCrosshair(page))!
  await canvas.click({ position: { x: box.width / 2 + 40, y: box.height / 2 + 25 } })
  await expect.poll(async () => (await link(page)).source).toBe('slices')
  const l = await link(page)
  const xh = (await sliceCrosshair(page))!
  expect(dist(xh, before)).toBeGreaterThan(1) // the click moved it
  // shared position = slice crosshair (LPS), via NiiVue's RAS event
  expect(dist(l.lps!, xh)).toBeLessThan(0.01)
  expect(dist(lpsToRas(l.lps!), [-xh[0], -xh[1], xh[2]])).toBeLessThan(0.01)
  expect(l.gltf).toEqual(lpsToGltf(LPS_TO_GLTF, l.lps!))
  expect(l.voxel).toEqual(lpsToIndex(GRID, l.lps!))
  await expect(page.locator('.slice-view').getByTestId('link-voxel')).toHaveText(lpsToIndex(GRID, l.lps!).ijk.join(', '))

  // the 3D model draws the marker at lps_to_gltf(point)
  await page.getByRole('tab', { name: '3D model' }).click()
  await expect.poll(() => page.evaluate(() => (window as unknown as { __ctvModelMarker?: { gltf: Vec3 } | null }).__ctvModelMarker?.gltf ?? null)).toEqual(l.gltf)
  await expect(page.getByTestId('model-canvas').getByTestId('link-lps')).toHaveText(fmt(l.lps!))
  expect(errors).toEqual([])
})

test('the link is off with a plain note when the scan grid is oblique', async ({ page }) => {
  const c = Math.cos(Math.PI / 9), s = Math.sin(Math.PI / 9)
  const tilted = [1, 0, 0, 0, c, -s, 0, s, c]
  await open(page, { ...INTAKE, direction: tilted, canonical_direction: tilted })
  await expect(page.getByTestId('model-canvas').getByTestId('link-readout')).toHaveText('Linked position is off: the scan grid is oblique.')
  const canvas = page.getByTestId('model-canvas').locator('canvas')
  const box = (await canvas.boundingBox())!
  await canvas.click({ position: { x: box.width / 2, y: box.height / 2 } })
  await page.waitForTimeout(500)
  const l = await link(page)
  expect(l.enabled).toBe(false)
  expect(l.lps).toBeNull()
})

test('screenshots with the public demo (SCREENSHOTS=1)', async ({ page }) => {
  test.skip(!SHOTS, 'screenshots only')
  await page.goto('./?result=demo/whole-skeleton/')
  await page.waitForFunction(() => (window as unknown as { __ctv?: unknown }).__ctv, null, { timeout: 60_000 })
  const canvas = page.getByTestId('model-canvas').locator('canvas')
  const box = (await canvas.boundingBox())!
  // a point on the pelvis / spine in the anterior view
  await canvas.click({ position: { x: box.width / 2, y: box.height * 0.42 } })
  await expect.poll(async () => (await link(page)).source).toBe('model')
  await page.getByRole('tab', { name: 'CT slices' }).click()
  await expect(page.getByText('Loading CT slices…')).toBeHidden({ timeout: 60_000 })
  await expect(page.locator('.slice-view').getByTestId('link-voxel')).not.toHaveText('not known')
  await page.waitForTimeout(2000)
  await page.screenshot({ path: path.join(OUT, 'ANN-28_demo_slices_crosshair.png') })
  await page.getByRole('tab', { name: '3D model' }).click()
  await page.locator('.isolate-bar').getByRole('button', { name: 'Show all' }).click()
  await page.getByRole('button', { name: 'Close' }).click()
  await page.waitForTimeout(1500)
  await page.screenshot({ path: path.join(OUT, 'ANN-28_demo_model_marker.png') })
  if (process.env.ANN28_VOLUME_SHOT) {
    await page.getByRole('tab', { name: '3D volume' }).click()
    await page.waitForFunction(() => (window as unknown as { __ctvVolume?: unknown }).__ctvVolume, null, { timeout: 60_000 })
    await page.waitForTimeout(2500)
    await page.screenshot({ path: process.env.ANN28_VOLUME_SHOT })
  }
})
