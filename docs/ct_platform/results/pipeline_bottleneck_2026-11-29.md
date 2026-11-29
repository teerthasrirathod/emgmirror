# Pipeline bottleneck measurement — 29 Nov 2026 (ANN-51, ANN-64)

Measured by the EM on the real server path (`emgmirror.ctapp.server`, default `skeletal` profile, CPU,
`moosez` not installed, as in the deployed container). Machine: 4 vCPU, 15 GB RAM.
Input: public TotalSegmentator dataset subject **s1152** (CC BY 4.0), 333×333×548 at 1.5 mm (61M voxels),
uploaded through the API exactly as a user would.

| Stage | Wall time | Resources | Notes |
|---|---|---|---|
| Upload → intake → 3D preview ready | **5 s** | — | ANN-55 instant volume view works on a real scan |
| Segmentation (TotalSegmentator `total`, CPU) | **> 30 min, not finished at time of writing** | 300–315 % CPU (all 4 cores), 5–7 GB RSS | **The bottleneck** |
| Meshing (ctmesh, 143 labels on a 1.5 mm whole-body grid) | **77 s** | 2.1 GB parent / 1.7 GB workers | measured separately on demo labels upsampled to 1.5 mm (lower bound; re-measure on real TotalSegmentator output) |

## Conclusions
1. Segmentation on CPU dominates (> 95 % of wall time). A GPU segmentation worker (ANN-51 part 1) is the
   lever; mesh optimisation is not, unless re-measurement on real labels says otherwise.
2. The "~43 min meshing" figure in `deploy/ctapp/README.md` (23 Nov) is not reproduced and should be re-measured.
3. Production asks for the `skeletal` profile (requires MOOSE) but the container excludes `moosez`, so
   peripheral bones are reported unavailable.

## Other defects found during this run
- An unmatched `torch`/`torchvision` pair crashes segmentation (`operator torchvision::nms does not exist`);
  the Dockerfile installs both unpinned (ANN-62).
- That crash was shown to the user as "Try a thinner-slice CT series" (`ctapp/server.py` `_run`) on a 1.5 mm
  scan; every unrecognised failure maps to that message (ANN-29).

## Reproduce
```bash
python scripts/ctmesh_fetch_totalseg.py OUT s1152     # or read ct.nii.gz from the archive as in the script
CTAPP_DEVICE=cpu python -m emgmirror.ctapp.server     # then upload OUT/s1152 ct.nii.gz via the UI or API
```
Research software; not for diagnosis.
