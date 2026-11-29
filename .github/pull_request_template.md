<!--
Title: "ANN-<id>: <summary>" only if this PR COMPLETES the Linear issue (merging auto-closes it).
       "Ref ANN-<id>: <summary>" for partial / evidence PRs.
Branch: ann-<id>-<slug>.  Only issues you CLAIMED in Linear (label agent-ready). The EM reviews and merges.
-->

## Linear
ANN-<id>: https://linear.app/anna-body-ct/issue/ANN-<id>

## What changed and why
-

## Acceptance criteria (copy from the issue, tick what this PR demonstrates)
- [ ]

## Tests (exact commands + counts; separate pre-existing failures from new ones)
```
python -m pytest tests/ctseg tests/ctmesh tests/test_ct_dicom.py tests/test_ct_validate.py tests/test_ctapp_modality.py tests/test_ctapp_preview.py -q
cd web/ct-viewer && npm ci && npm run build && npx playwright test --trace off
```
Result:

## Evidence
Screenshots / clips for UI work (synthetic or public data only), timings, benchmark JSON:

## Data provenance
Datasets used and their licences (no patient data, no weights in git):

## Known limitations / follow-ups
-

## Checklist
- [ ] Claimed in Linear; READY comment posted after opening this PR
- [ ] No patient data, identifiers, credentials, tokens or model weights
- [ ] Geometry / provenance preserved; measured vs reference/derived views labelled; no HU wording for MR
- [ ] No clinical or diagnostic claims
- [ ] No cloud resources created or changed
