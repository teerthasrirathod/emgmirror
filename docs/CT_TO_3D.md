# CT volume to 3D result path

**Research software; not for diagnosis or surgical planning.**

The current application path is `ctapp.server`: it accepts a CT upload, normalizes it for processing, invokes configured segmentation task(s), converts available labels to 3D surfaces with QC/provenance, and serves the `web/ct-viewer` result.

```text
DICOM/NIfTI upload
  → intake and geometry checks
  → canonical volume + retained source metadata
  → model/task planner and segmentation status
  → label map + QC
  → 3D surfaces + provenance
  → CT slices and 3D viewer
```

The scan is viewable before segmentation finishes: right after intake the worker copies the canonical volume to `result/ct.nii.gz`, writes a display-only block-averaged `result/ct_render.nii.gz` and `result/preview.json` (`"stage": "preview"`), and the job status reports `preview.ready` and the step `preview_ready`. The viewer opens it as a direct volume rendering, labelled as rendered from the scan with nothing identified, while segmentation and meshing continue. `result/manifest.json` is written only when the 3D model is complete (`"stage": "complete"`); if segmentation or meshing fails the job reports the failure and the preview stays served.

Large thin-slice studies (ANN-25): intake holds one decoded int16 copy of the volume (measured ~2.3 bytes/voxel for DICOM, ~4 for NIfTI; estimated at 3 and 5), so a 512x512x1500 CT fits the default `CTAPP_MAX_WORKING_BYTES` of 4 GiB. When an axis exceeds 512 voxels the worker also writes `result/ct_preview.nii.gz` (and, once segmented, `labels_preview.nii.gz`), block-averaged to at most 512 voxels per axis, for the browser's slice views; `ct.nii.gz` stays at full resolution for segmentation and download.

Uploads with several series or volumes: after the last upload part, `GET /api/jobs/{job}/series` lists the DICOM series (number, description, kernel, slice thickness/spacing, matrix, slice count, modality, usability, problems) or the volume files of a ZIP, with `default` (the automatic choice) and `selectable` (more than one usable candidate). `POST /api/jobs/{job}/start?series=<id>` overrides the default; `intake.json` records `selection: "user"` or `"auto"` and `selected_candidate`. The upload page shows the list when `selectable` is true.

A failed job's status carries `error` (plain text), `error_class`, `action` (suggested next step) and `retryable` (`emgmirror/ctapp/failures.py`). The classes are `input_refused` (the engine's `refused:` text or an intake error; upload a different series), `out_of_memory` (MemoryError, killed by a signal, CUDA or host allocation failure), `timeout`, `model_unavailable` (missing package, model or weights; never the scan's fault) and `internal` ("Something went wrong on our side (reference <job id>)"). `POST /api/jobs/{job}/retry` re-queues a failed, retryable job from its stored upload after removing the failed attempt's outputs (at most 3 retries). A completed manifest sets `processing.partial` and `processing.partial_reasons` only when an anatomy model run was unavailable or failed (with the catalog anatomy it did not model); the viewer shows these as a notice. Finding analysis is out of MVP scope: its `not_scheduled` status stays in `analysis.json` and does not make a run partial.

The active local entrypoint is `ct3d` (Python module: `emgmirror.ctapp.server`). The hosted container is defined in `deploy/ctapp/`. The older threshold-driven local builder and embedded CT page have been removed so there is one user-facing CT build path. Shared DICOM, geometry validation, and mesh benchmark helpers remain under `src/emgmirror/ct/` while the current pipeline uses them.

## Interpretation boundary

Input support means a file or series can be read while preserving its spatial geometry. It does not mean every model covers the anatomy in the scan. The result must distinguish segmented, not scheduled, unavailable, failed, and not detected structures. Resampling or other transformations must be recorded.

A segmentation is not fracture detection. Fracture candidates require a dedicated task and region-specific evaluation with expert-labeled cases. 3D overlays must map back to the original CT so reviewers can inspect the evidence.

Do not represent synthetic anatomy, reference meshes, or super-resolved detail as scan-derived findings. Preserve original CT data and scan-derived masks as separate provenance-bearing artifacts.

See `docs/ct_platform/` for dataset catalog/protocol, segmentation plan, geometry and mesh requirements, and evaluation notes.
