import type { LinkState } from './useLinkedPosition'
import { COPY } from '../ui/copy'

/** one decimal, without a "-0.0" */
const mm = (v: number) => {
  const r = Math.round(v * 10) / 10
  return (r === 0 ? 0 : r).toFixed(1)
}

/** Small readout of the shared position: LPS mm (1 decimal) and the voxel index in the CT grid. */
export default function PositionReadout({ link }: { link: LinkState }) {
  if (!link.enabled) {
    return (
      <div className="link-readout off" role="note" data-testid="link-readout">
        {COPY.linkOff(link.reason ?? '')}
      </div>
    )
  }
  const p = link.point
  return (
    <div className="link-readout" role="status" aria-live="polite" aria-label={COPY.linkLabel} data-testid="link-readout">
      <strong>{COPY.linkLabel}</strong>
      {p ? (
        <>
          <span>
            {COPY.linkLps}{' '}
            <output data-testid="link-lps">
              {mm(p.lps[0])}, {mm(p.lps[1])}, {mm(p.lps[2])}
            </output>
          </span>
          <span title={link.gridSource === 'slices' ? COPY.linkVoxelGridSlices : undefined}>
            {COPY.linkVoxel}{' '}
            <output data-testid="link-voxel">
              {!link.voxel ? COPY.linkVoxelUnknown : link.voxel.inside ? link.voxel.ijk.join(', ') : COPY.linkVoxelOutside}
            </output>
            {link.gridSource === 'slices' && link.voxel && <sup aria-label={COPY.linkVoxelGridSlices}>*</sup>}
          </span>
          <button type="button" onClick={link.clear}>
            {COPY.linkClear}
          </button>
        </>
      ) : (
        <span className="hint">{COPY.linkHint}</span>
      )}
    </div>
  )
}
