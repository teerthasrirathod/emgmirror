// Coordinate maths for the linked position between the 3D model, the CT slices and the 3D volume (ANN-28).
// Pure functions, no DOM or three.js, so they can be unit tested on their own.
//
// Frames:
//  * LPS mm: DICOM patient coordinates, x to the patient's left, y posterior, z superior. The shared position is
//    stored in this frame. Mesh vertices, finding evidence and the SimpleITK grids written by intake use it.
//  * glTF m: the 3D model. `manifest.lps_to_gltf` (4x4, row-major) maps LPS mm to glTF metres (+Y up). Going back
//    uses the exact inverse of that matrix; nothing is inferred from pixels.
//  * RAS mm: NIfTI world / NiiVue. x to the patient's right, y anterior, z superior. RAS = (-x, -y, z) of LPS: only
//    the x and y signs flip, the origin and scale are shared. NiiVue's crosshair (getCrosshairPos / setCrosshairPos
//    and the `locationChange` event's `mm`) is in RAS mm.
//  * voxel index (i, j, k): position in a CT grid, with LPS = origin + D · diag(spacing) · [i, j, k]. D is the
//    3x3 direction matrix as SimpleITK writes it (row-major, column c = LPS direction of index axis c).

export type Vec3 = [number, number, number]
export type Mat4 = number[][]

const finite = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n)

/** A 4x4 affine (last row 0 0 0 1) with finite entries and a non-singular 3x3 part, or null. */
export function parseAffine(m: unknown): Mat4 | null {
  if (!Array.isArray(m) || m.length !== 4) return null
  if (!m.every((row) => Array.isArray(row) && row.length === 4 && row.every(finite))) return null
  const a = m as number[][]
  const last = a[3]
  if (Math.abs(last[0]) > 1e-12 || Math.abs(last[1]) > 1e-12 || Math.abs(last[2]) > 1e-12 || Math.abs(last[3] - 1) > 1e-12) return null
  const det = det3(a.slice(0, 3).map((r) => r.slice(0, 3)))
  if (!Number.isFinite(det) || Math.abs(det) < 1e-15) return null
  return a.map((r) => [...r])
}

export function det3(m: number[][]): number {
  return (
    m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1]) -
    m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0]) +
    m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
  )
}

/** Inverse of a 3x3 matrix (adjugate / determinant). */
export function invert3(m: number[][]): number[][] {
  const d = det3(m)
  if (!d) throw new Error('singular matrix')
  const [[a, b, c], [e, f, g], [h, i, j]] = m
  return [
    [(f * j - g * i) / d, (c * i - b * j) / d, (b * g - c * f) / d],
    [(g * h - e * j) / d, (a * j - c * h) / d, (c * e - a * g) / d],
    [(e * i - f * h) / d, (b * h - a * i) / d, (a * f - b * e) / d],
  ]
}

/** Exact inverse of an affine 4x4: [R t; 0 1]^-1 = [R^-1  -R^-1 t; 0 1]. */
export function invertAffine(m: Mat4): Mat4 {
  const R = invert3(m.slice(0, 3).map((r) => r.slice(0, 3)))
  const t = [m[0][3], m[1][3], m[2][3]]
  const ti = R.map((r) => -(r[0] * t[0] + r[1] * t[1] + r[2] * t[2]))
  return [[...R[0], ti[0]], [...R[1], ti[1]], [...R[2], ti[2]], [0, 0, 0, 1]]
}

export function applyAffine(m: Mat4, p: Vec3): Vec3 {
  return [0, 1, 2].map((r) => m[r][0] * p[0] + m[r][1] * p[1] + m[r][2] * p[2] + m[r][3]) as Vec3
}

/** LPS mm to glTF metres with `manifest.lps_to_gltf`. */
export function lpsToGltf(lpsToGltfMatrix: Mat4, lps: Vec3): Vec3 {
  return applyAffine(lpsToGltfMatrix, lps)
}

/** glTF metres back to LPS mm with the exact inverse of `manifest.lps_to_gltf`. */
export function gltfToLps(lpsToGltfMatrix: Mat4, gltf: Vec3): Vec3 {
  return applyAffine(invertAffine(lpsToGltfMatrix), gltf)
}

/** LPS mm to RAS mm (NiiVue world): flip the signs of x and y. Its own inverse. */
export function lpsToRas(p: Vec3): Vec3 {
  return [-p[0], -p[1], p[2]]
}
export const rasToLps = lpsToRas

/** A CT grid in LPS mm (SimpleITK convention). */
export interface Grid {
  dims: Vec3
  spacing: Vec3
  origin: Vec3
  /** 9 numbers, row-major 3x3; column c is the LPS direction of index axis c */
  direction: number[]
}

/** 3x3 direction matrix from SimpleITK's flat row-major tuple. */
function dirMatrix(d: number[]): number[][] {
  return [d.slice(0, 3), d.slice(3, 6), d.slice(6, 9)]
}

/** Unit, mutually orthogonal direction columns (tolerance 1e-3), as SimpleITK requires. */
export function directionValid(d: unknown): d is number[] {
  if (!Array.isArray(d) || d.length !== 9 || !d.every(finite)) return false
  const M = dirMatrix(d as number[])
  const col = (c: number) => [M[0][c], M[1][c], M[2][c]]
  const dot = (a: number[], b: number[]) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
  for (let a = 0; a < 3; a++) {
    if (Math.abs(dot(col(a), col(a)) - 1) > 1e-3) return false
    for (let b = a + 1; b < 3; b++) if (Math.abs(dot(col(a), col(b))) > 1e-3) return false
  }
  return true
}

/**
 * True when an index axis is not aligned with a patient axis: the largest direction component of some column is
 * below 0.98 (about 11 degrees), the rule `emgmirror.ct.dicom` uses to call a slice normal oblique.
 */
export function isOblique(d: number[]): boolean {
  const M = dirMatrix(d)
  for (let c = 0; c < 3; c++) {
    if (Math.max(Math.abs(M[0][c]), Math.abs(M[1][c]), Math.abs(M[2][c])) < 0.98) return true
  }
  return false
}

/** Voxel index (i, j, k) to LPS mm. */
export function indexToLps(g: Grid, ijk: Vec3): Vec3 {
  const M = dirMatrix(g.direction)
  const s = [ijk[0] * g.spacing[0], ijk[1] * g.spacing[1], ijk[2] * g.spacing[2]]
  return [0, 1, 2].map((r) => g.origin[r] + M[r][0] * s[0] + M[r][1] * s[1] + M[r][2] * s[2]) as Vec3
}

/** LPS mm to the continuous voxel index: diag(1/spacing) · D^-1 · (p - origin). */
export function lpsToContinuousIndex(g: Grid, lps: Vec3): Vec3 {
  const Di = invert3(dirMatrix(g.direction))
  const d = [lps[0] - g.origin[0], lps[1] - g.origin[1], lps[2] - g.origin[2]]
  return [0, 1, 2].map((r) => (Di[r][0] * d[0] + Di[r][1] * d[1] + Di[r][2] * d[2]) / g.spacing[r]) as Vec3
}

/** Nearest voxel (i, j, k) to an LPS point, and whether it lies inside the grid. */
export function lpsToIndex(g: Grid, lps: Vec3): { ijk: Vec3; inside: boolean } {
  const c = lpsToContinuousIndex(g, lps)
  // -0 prints as "-0": normalise
  const ijk = c.map((v) => Math.round(v) + 0) as Vec3
  const inside = ijk.every((v, a) => v >= 0 && v <= g.dims[a] - 1)
  return { ijk, inside }
}

/** A grid from a record with SimpleITK-style keys (preview.json `grid`, or intake `canonical_*`). */
export function gridFromRecord(r: unknown, prefix = ''): Grid | null {
  if (!r || typeof r !== 'object') return null
  const o = r as Record<string, unknown>
  const v3 = (x: unknown): x is number[] => Array.isArray(x) && x.length === 3 && x.every(finite)
  const dims = o[`${prefix}dimensions_xyz`], spacing = o[`${prefix}spacing_mm_xyz`], origin = o[`${prefix}origin_mm`]
  const direction = o[`${prefix}direction`]
  if (!v3(dims) || !v3(spacing) || !v3(origin) || !directionValid(direction)) return null
  if (dims.some((n) => n < 1) || spacing.some((s) => !(s > 0))) return null
  return { dims: [...dims] as Vec3, spacing: [...spacing] as Vec3, origin: [...origin] as Vec3, direction: [...direction] }
}

/** A grid (LPS) from a NIfTI voxel-to-RAS affine and its dimensions. */
export function gridFromRasAffine(affine: unknown, dims: unknown): Grid | null {
  const A = parseAffine(affine)
  if (!A || !Array.isArray(dims) || dims.length < 3 || !dims.slice(0, 3).every(finite)) return null
  // LPS affine = diag(-1, -1, 1) · RAS affine
  const L = A.map((row, r) => (r < 2 ? row.map((v) => 0 - v) : row))
  const spacing = [0, 1, 2].map((c) => Math.hypot(L[0][c], L[1][c], L[2][c])) as Vec3
  if (spacing.some((s) => !(s > 0))) return null
  const direction: number[] = []
  for (let r = 0; r < 3; r++) for (let c = 0; c < 3; c++) direction.push(L[r][c] / spacing[c] + 0)
  return { dims: dims.slice(0, 3) as Vec3, spacing, origin: [L[0][3], L[1][3], L[2][3]], direction }
}

export interface GeometryCheck {
  /** false: the link is off and `reason` says why in plain words */
  ok: boolean
  reason?: string
  /** LPS mm <-> glTF m, when the result has a 3D model */
  lpsToGltf: Mat4 | null
  /** grid for the voxel index; null until known (e.g. read from the loaded slice volume) */
  grid: Grid | null
  /** where the grid came from */
  gridSource: 'intake' | 'preview' | null
}

/**
 * Decide whether the scan geometry is trustworthy enough to link 2D and 3D, from what the result records:
 *  * `lps_to_gltf` (manifest): required when there is a 3D model; must be a non-singular 4x4 affine.
 *  * `intake.direction` / `intake.canonical_direction` and `preview.grid.direction` (SimpleITK direction cosines,
 *    written by ctapp intake / server): when intake geometry is recorded, the direction cosines must be present and
 *    orthonormal, and the grid must not be oblique (NiiVue draws an oblique grid in voxel order, so a slice
 *    crosshair would not sit exactly on the physical point). An explicit `oblique: true` flag is honoured too.
 */
export function checkGeometry(opts: { hasModel: boolean; lpsToGltf?: unknown; intake?: unknown; previewGrid?: unknown }): GeometryCheck {
  const M = opts.lpsToGltf === undefined || opts.lpsToGltf === null ? null : parseAffine(opts.lpsToGltf)
  const off = (reason: string): GeometryCheck => ({ ok: false, reason, lpsToGltf: null, grid: null, gridSource: null })
  if (opts.hasModel && !M) {
    return off(opts.lpsToGltf == null ? 'the result does not record its 3D coordinate transform (lps_to_gltf).' : 'the 3D coordinate transform (lps_to_gltf) is not a valid matrix.')
  }
  const intake = opts.intake && typeof opts.intake === 'object' ? (opts.intake as Record<string, unknown>) : null
  const pg = opts.previewGrid && typeof opts.previewGrid === 'object' ? (opts.previewGrid as Record<string, unknown>) : null
  const flagged = [intake, pg].some((r) => r && (r.oblique === true || r.is_oblique === true))
  if (flagged) return off('the scan is marked as oblique.')
  const dirs: unknown[] = []
  if (intake) {
    if (!('direction' in intake) && !('canonical_direction' in intake)) return off('the scan record has no direction cosines.')
    if ('direction' in intake) dirs.push(intake.direction)
    if ('canonical_direction' in intake) dirs.push(intake.canonical_direction)
  }
  if (pg) {
    if (!('direction' in pg)) return off('the scan record has no direction cosines.')
    dirs.push(pg.direction)
  }
  for (const d of dirs) {
    if (!directionValid(d)) return off('the direction cosines of the scan are missing or invalid.')
    if (isOblique(d)) return off('the scan grid is oblique.')
  }
  let grid: Grid | null = null
  let gridSource: GeometryCheck['gridSource'] = null
  if (intake) {
    grid = gridFromRecord(intake, 'canonical_')
    if (grid) gridSource = 'intake'
  }
  if (!grid && pg) {
    grid = gridFromRecord(pg)
    if (grid) gridSource = 'preview'
  }
  return { ok: true, lpsToGltf: M, grid, gridSource }
}
