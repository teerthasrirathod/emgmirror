import { expect, test } from '@playwright/test'
import {
  checkGeometry,
  gltfToLps,
  gridFromRasAffine,
  gridFromRecord,
  indexToLps,
  invertAffine,
  isOblique,
  lpsToContinuousIndex,
  lpsToGltf,
  lpsToIndex,
  lpsToRas,
  rasToLps,
  type Grid,
  type Vec3,
} from '../src/lib/coords'

// ANN-28: pure unit tests of the coordinate maths behind the linked position (no browser needed).

// the matrix ctmesh.geometry writes to manifest.lps_to_gltf
const LPS_TO_GLTF = [
  [0.001, 0, 0, 0],
  [0, 0, 0.001, 0],
  [0, -0.001, 0, 0],
  [0, 0, 0, 1],
]

function rotation(axis: Vec3, deg: number): number[][] {
  const n = Math.hypot(...axis)
  const [x, y, z] = axis.map((v) => v / n)
  const t = (deg * Math.PI) / 180, c = Math.cos(t), s = Math.sin(t), C = 1 - c
  return [
    [c + x * x * C, x * y * C - z * s, x * z * C + y * s],
    [y * x * C + z * s, c + y * y * C, y * z * C - x * s],
    [z * x * C - y * s, z * y * C + x * s, c + z * z * C],
  ]
}

const dist = (a: Vec3, b: Vec3) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])

// deterministic pseudo-random points spanning a whole-body field of view (mm)
function points(n: number): Vec3[] {
  let seed = 12345
  const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31) * 2 - 1
  return Array.from({ length: n }, () => [rnd() * 400, rnd() * 400, rnd() * 1000] as Vec3)
}

test('LPS -> glTF -> LPS round trip is within 0.01 mm (manifest matrix)', () => {
  for (const p of points(500)) {
    const g = lpsToGltf(LPS_TO_GLTF, p)
    expect(dist(gltfToLps(LPS_TO_GLTF, g), p)).toBeLessThanOrEqual(0.01)
  }
  // axes as documented: +X left, +Y superior, +Z anterior, metres
  expect(lpsToGltf(LPS_TO_GLTF, [10, 20, 30])).toEqual([0.01, 0.03, -0.02])
})

test('round trip holds for a general affine (rotation, scale, translation) and the inverse is exact', () => {
  const R = rotation([0.3, 1, 0.2], 25)
  const M = [
    [...R[0].map((v) => v * 0.001), 0.12],
    [...R[1].map((v) => v * 0.001), -0.4],
    [...R[2].map((v) => v * 0.001), 1.3],
    [0, 0, 0, 1],
  ]
  for (const p of points(500)) expect(dist(gltfToLps(M, lpsToGltf(M, p)), p)).toBeLessThanOrEqual(0.01)
  const I = invertAffine(M)
  // M · M^-1 = identity
  for (let r = 0; r < 4; r++)
    for (let c = 0; c < 4; c++) {
      const v = [0, 1, 2, 3].reduce((acc, k) => acc + M[r][k] * I[k][c], 0)
      expect(v).toBeCloseTo(r === c ? 1 : 0, 9)
    }
})

test('LPS <-> RAS flips the signs of x and y only', () => {
  expect(lpsToRas([12.5, -30, 77])).toEqual([-12.5, 30, 77])
  expect(rasToLps(lpsToRas([1, 2, 3]))).toEqual([1, 2, 3])
})

test('LPS -> voxel index uses origin, spacing and direction (axis-aligned grid)', () => {
  // SimpleITK reading of a typical axial CT stored in RAS order: direction diag(-1, -1, 1)
  const g: Grid = { dims: [512, 512, 300], spacing: [0.8, 0.8, 2.5], origin: [200, 180, -600], direction: [-1, 0, 0, 0, -1, 0, 0, 0, 1] }
  expect(indexToLps(g, [0, 0, 0])).toEqual([200, 180, -600])
  // voxel (10, 20, 30): x = 200 - 8, y = 180 - 16, z = -600 + 75
  expect(lpsToIndex(g, [192, 164, -525])).toEqual({ ijk: [10, 20, 30], inside: true })
  // nearest voxel when between centres
  expect(lpsToIndex(g, [192.3, 163.7, -524]).ijk).toEqual([10, 20, 30])
  expect(lpsToIndex(g, [500, 0, 0]).inside).toBe(false)
  expect(isOblique(g.direction)).toBe(false)
})

test('LPS -> voxel index is exact on an oblique, anisotropic grid', () => {
  const R = rotation([0.3, 1, 0.2], 25)
  const g: Grid = { dims: [48, 64, 64], spacing: [1.2, 1.0, 1.6], origin: [-20, 35, 600], direction: R.flat() }
  expect(isOblique(g.direction)).toBe(true)
  for (const ijk of [[0, 0, 0], [5, 17, 40], [47, 63, 63]] as Vec3[]) {
    const c = lpsToContinuousIndex(g, indexToLps(g, ijk))
    c.forEach((v, a) => expect(v).toBeCloseTo(ijk[a], 9))
  }
})

test('grid from a NIfTI RAS affine matches the LPS grid', () => {
  const ras = [
    [-0.8, 0, 0, -200],
    [0, -0.8, 0, -180],
    [0, 0, 2.5, -600],
    [0, 0, 0, 1],
  ]
  const g = gridFromRasAffine(ras, [512, 512, 300])!
  expect(g.spacing).toEqual([0.8, 0.8, 2.5])
  expect(g.origin).toEqual([200, 180, -600])
  expect(g.direction).toEqual([1, 0, 0, 0, 1, 0, 0, 0, 1])
  // the same voxel through both routes
  const lps = indexToLps(g, [10, 20, 30])
  const r = [0, 1, 2].map((k) => ras[k][0] * 10 + ras[k][1] * 20 + ras[k][2] * 30 + ras[k][3]) as Vec3
  expect(dist(lpsToRas(lps), r)).toBeLessThan(1e-9)
})

test('geometry check: the link is off when lps_to_gltf, direction cosines or an axis-aligned grid are missing', () => {
  const intake = {
    direction: [1, 0, 0, 0, 1, 0, 0, 0, 1],
    canonical_dimensions_xyz: [64, 64, 40],
    canonical_spacing_mm_xyz: [1, 1, 2],
    canonical_origin_mm: [-32, -32, 0],
    canonical_direction: [1, 0, 0, 0, 1, 0, 0, 0, 1],
  }
  const ok = checkGeometry({ hasModel: true, lpsToGltf: LPS_TO_GLTF, intake })
  expect(ok.ok).toBe(true)
  expect(ok.gridSource).toBe('intake')
  expect(ok.grid?.dims).toEqual([64, 64, 40])

  expect(checkGeometry({ hasModel: true, intake }).ok).toBe(false)
  expect(checkGeometry({ hasModel: true, lpsToGltf: [[1, 0], [0, 1]], intake }).reason).toMatch(/not a valid matrix/)
  // no model (preview / MR volume-only): the transform is not needed
  expect(checkGeometry({ hasModel: false, intake }).ok).toBe(true)

  const { direction: _d, canonical_direction: _c, ...noDir } = intake
  void _d
  void _c
  expect(checkGeometry({ hasModel: true, lpsToGltf: LPS_TO_GLTF, intake: noDir }).reason).toMatch(/no direction cosines/)
  expect(checkGeometry({ hasModel: true, lpsToGltf: LPS_TO_GLTF, intake: { ...intake, canonical_direction: [1, 0, 0] } }).reason).toMatch(/missing or invalid/)
  const tilted = rotation([1, 0, 0], 20).flat()
  expect(checkGeometry({ hasModel: true, lpsToGltf: LPS_TO_GLTF, intake: { ...intake, direction: tilted, canonical_direction: tilted } }).reason).toMatch(/oblique/)
  expect(checkGeometry({ hasModel: false, previewGrid: { dimensions_xyz: [4, 4, 4], spacing_mm_xyz: [1, 1, 1], origin_mm: [0, 0, 0], oblique: true } }).ok).toBe(false)
  // a result without any intake record (public demo) keeps the link on, voxel grid read from the slices later
  const demo = checkGeometry({ hasModel: true, lpsToGltf: LPS_TO_GLTF })
  expect(demo.ok).toBe(true)
  expect(demo.grid).toBeNull()
  // preview.json grid
  const pv = gridFromRecord({ dimensions_xyz: [4, 5, 6], spacing_mm_xyz: [1, 1, 1], origin_mm: [0, 0, 0], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1] })
  expect(pv?.dims).toEqual([4, 5, 6])
})
