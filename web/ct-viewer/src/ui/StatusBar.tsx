import { LABEL_STATUS } from '../lib/build'
import { short } from '../lib/hash'
import type { ProcessingSummary, StudyInfo } from '../lib/manifest'
import type { Approval } from '../review/review'
import { COPY } from './copy'

interface Props {
  study: StudyInfo | null
  versionHash: string | null
  approval: Approval | null
  approved: boolean
  reference: boolean
  offline: { online: boolean; savedAt: string | null }
  onOpenReview?: () => void
  /** the result's processing summary: a partial run shows a notice of what was not done */
  processing?: ProcessingSummary
}

const MAX_NAMES = 8

/** Visible notice for a partial run (``processing.partial``), built only from the reasons the server reported. */
export function PartialNotice({ processing }: { processing?: ProcessingSummary }) {
  if (!processing?.partial) return null
  const reasons = processing.partial_reasons ?? []
  const models = reasons.filter((r) => r.code.startsWith('model_'))
  const others = reasons.filter((r) => !r.code.startsWith('model_'))
  const names = [...new Set(models.flatMap((r) => r.structures ?? []))]
  return (
    <div className="partial-notice" role="note" data-testid="partial-notice">
      {models.length > 0 && (
        <p>
          <strong>{COPY.partialTitle((processing.profile ?? 'skeletal') === 'skeletal')}</strong>{' '}
          {names.length
            ? `${names.slice(0, MAX_NAMES).join(', ')}${names.length > MAX_NAMES ? `, ${COPY.partialMore(names.length - MAX_NAMES)}` : ''}.`
            : models.map((r) => r.message).join(' ')}
        </p>
      )}
      {others.map((r) => (
        <p key={r.code}>{r.message}</p>
      ))}
    </div>
  )
}

export default function StatusBar(p: Props) {
  const missing = !p.study || !p.study.study_hash
  return (
    <div className="statusbar">
      <div className={`label-banner ${LABEL_STATUS}`} role="note">
        {COPY.label[LABEL_STATUS]}
      </div>
      <div className="idbar" aria-label={COPY.idLabel} data-testid="study-ids">
        {missing ? (
          <span className="id-missing" role="alert">
            {COPY.studyMissing}
          </span>
        ) : (
          <>
            <span>
              <b>{COPY.studyDate}</b> {p.study!.study_date || COPY.notRecorded}
            </span>
            <span>
              <b>{COPY.series}</b> {p.study!.series_description || COPY.notRecorded}
            </span>
            <span>
              <b>{COPY.studyId}</b> <code>{short(p.study!.study_hash)}</code>
            </span>
          </>
        )}
        <span>
          <b>{COPY.version}</b> <code data-testid="version-hash">{short(p.versionHash)}</code>
        </span>
        <button
          className={`approval ${p.approved ? 'ok' : 'no'}`}
          data-testid="approval-status"
          onClick={p.onOpenReview}
          disabled={!p.onOpenReview}
          aria-label={p.approved && p.approval ? COPY.approvedLong(p.approval) : COPY.notApprovedLong}
        >
          {p.approved && p.approval ? COPY.approvedShort(p.approval) : COPY.notApproved}
        </button>
        {(p.reference || p.offline.savedAt || !p.offline.online) && (
          <span className={`net ${p.offline.online ? '' : 'off'}`}>
            {p.offline.online ? COPY.online : COPY.offlineNow}
            {p.offline.savedAt ? ` · ${COPY.savedAt(p.offline.savedAt)}` : ''}
          </span>
        )}
      </div>
      <PartialNotice processing={p.processing} />
      {p.reference && !p.approved && (
        <div className="ref-warning" role="alert">
          {COPY.refNotApproved}
        </div>
      )}
    </div>
  )
}
