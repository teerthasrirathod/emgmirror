"""Hounsfield-unit check for CT uploads (ANN-61).

Volume files (NIfTI / NRRD / MHA) carry no guarantee that their intensities are HU. A common failure is a
constant offset: the volume was stored as HU + 1000 or HU + 1024 (unsigned storage, rescale intercept dropped),
which shifts every display preset and feeds non-HU values to segmentation.

``check`` measures robust tissue peaks on a strided subsample (the method of
:func:`emgmirror.ct.validate.hu_sanity`, without labels) for each candidate offset in :data:`OFFSETS` and decides:

* ``ok``: the volume is in HU as stored (offset 0 lands air / fat / muscle / bone in their bands).
* ``corrected``: a constant offset of 1000 or 1024 lands them in their bands; ``apply`` subtracts it.
* ``refused``: no candidate fits; intake stops with :data:`REFUSED_MESSAGE`.
* ``not_verified``: DICOM input whose measurement did not fit (DICOM already has rescale applied and is never
  corrected or refused), or a volume too small to measure (fewer than :data:`MIN_VOXELS` voxels).
* ``not_applicable``: MR and X-ray.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import numpy as np

from emgmirror.ct.validate import HU_EXPECTED, _peak, _strided

OFFSETS = (0, 1000, 1024)
CORRECTED_NOTICE = "This scan's intensity scale was adjusted to standard CT units."
REFUSED_MESSAGE = (
    "This scan's intensities are not in Hounsfield units, so it can't be processed safely. "
    "Please upload the original DICOM series."
)
MAX_SAMPLES = 2_000_000
MIN_VOXELS = 32 ** 3  # below this the tissue histograms are not meaningful (no real CT is this small)
HU_FLOOR = -1024
# An offset is only considered when the stored values are essentially non-negative: HU data always holds
# negative values (air, fat, lung), offset-stored data does not. This keeps HU scans that merely fail the
# measurement (e.g. tightly cropped, no air) from being shifted by 1000.
OFFSET_MAX_NEGATIVE_P = 0.5  # percentile of the stored values ...
OFFSET_MIN_STORED = -100.0  # ... that must be at or above this for a non-zero offset
AIR_WINDOW = (-1100.0, -200.0)
AIR_MIN_FRACTION = 0.02  # air peak must hold >= 2 % of all samples within +-50 HU
BODY_THRESHOLD = -500.0
CORTICAL_WINDOW = (400.0, 3000.0)
CORTICAL_MIN_FRACTION = 0.002  # of body samples; fewer means "no bone measured" (not a failure)
NOMINAL = {"air": (-1000.0, 50.0), "fat": (-100.0, 40.0), "muscle": (50.0, 30.0)}  # centre, scale for the score


def _measure(v: np.ndarray) -> dict:
    """Tissue peaks of a sample already shifted to the candidate scale."""
    n = v.size
    exp = HU_EXPECTED
    out: dict = {}
    a = v[(v > AIR_WINDOW[0]) & (v < AIR_WINDOW[1])]
    if a.size >= 50:
        h, e = np.histogram(a, bins=np.arange(AIR_WINDOW[0], AIR_WINDOW[1] + 5.0, 5.0))
        mode = float(e[np.argmax(h)] + 2.5)
        frac = float(np.sum(np.abs(a - mode) <= 50) / max(n, 1))
    else:
        mode, frac = float("nan"), 0.0
    found = frac >= AIR_MIN_FRACTION
    out["air"] = {"value": mode, "fraction": round(frac, 4), "found": found,
                  "ok": bool(found and exp["air"][0] <= mode <= exp["air"][1])}
    body = v[v > BODY_THRESHOLD]
    for name, (lo, hi) in (("fat", (-250.0, -20.0)), ("muscle", (-20.0, 150.0))):
        m, frac, peak = _peak(body, lo, hi, body.size)
        out[name] = {"value": m, "fraction": round(frac, 4), "found": peak,
                     "ok": bool(peak and exp[name][0] <= m <= exp[name][1])}
    cv = body[(body > CORTICAL_WINDOW[0]) & (body < CORTICAL_WINDOW[1])]
    found = cv.size >= max(20, CORTICAL_MIN_FRACTION * body.size)
    med = float(np.median(cv)) if cv.size else float("nan")
    out["cortical"] = {"value": med, "n": int(cv.size), "found": bool(found),
                       "ok": bool(found and exp["cortical"][0] <= med <= exp["cortical"][1])}
    soft = out["fat"]["ok"] or out["muscle"]["ok"]
    bone_fine = out["cortical"]["ok"] or not out["cortical"]["found"]
    if out["air"]["found"]:
        fits = out["air"]["ok"] and soft and bone_fine
    else:  # no air in the field of view (tight crop): both soft-tissue peaks must fit
        fits = out["fat"]["ok"] and out["muscle"]["ok"] and bone_fine
    score = sum(abs(out[k]["value"] - c) / s for k, (c, s) in NOMINAL.items() if out[k]["found"])
    for k in ("air", "fat", "muscle", "cortical"):
        out[k]["value"] = round(out[k]["value"], 1) if math.isfinite(out[k]["value"]) else None
    out["fits"] = bool(fits)
    out["score"] = round(float(score), 3)
    return out


def check(image, *, dicom: bool = False, max_samples: int = MAX_SAMPLES) -> dict:
    """Decide whether ``image`` (a SimpleITK CT volume) is in HU, offset by a constant, or neither.

    Returns the ``hu_check`` record (``status``, ``offset`` when corrected, ``measured`` per candidate, the
    method and thresholds). Does not modify the image.
    """
    import SimpleITK as sitk

    t0 = time.perf_counter()
    view = sitk.GetArrayViewFromImage(image)
    record: dict = {
        "method": ("tissue peaks on a strided subsample (air: histogram mode of all voxels in -1100..-200; "
                   "fat / muscle: histogram modes of body voxels > -500 in -250..-20 / -20..150; cortical: median "
                   "of body voxels in 400..3000), tested at stored-value offsets " + ", ".join(map(str, OFFSETS))),
        "expected_ranges_hu": {k: list(v) for k, v in HU_EXPECTED.items()},
    }
    if view.size < MIN_VOXELS:
        record.update(status="not_verified", reason=f"volume has fewer than {MIN_VOXELS} voxels; too small to measure")
        return record
    st = _strided(view.shape, max_samples)
    s = np.asarray(view[st], np.float32).ravel()
    s = s[np.isfinite(s)]
    low = float(np.percentile(s, OFFSET_MAX_NEGATIVE_P))
    offsets = OFFSETS if (not dicom and low >= OFFSET_MIN_STORED) else (0,)
    measured = {str(c): _measure(s - c) for c in offsets}
    record.update(n_samples=int(s.size), stride=int(st[0].step), stored_p0_5=round(low, 1),
                  candidates_tested=list(offsets), measured=measured)
    if measured["0"]["fits"]:
        record["status"] = "ok"
    elif dicom:
        record.update(status="not_verified",
                      reason="DICOM rescale slope/intercept already applied; measured peaks did not fit the HU bands")
    else:
        fitting = [c for c in offsets if c and measured[str(c)]["fits"]]
        if fitting:
            best = min(fitting, key=lambda c: measured[str(c)]["score"])
            record.update(status="corrected", offset=int(best), notice=CORRECTED_NOTICE)
        else:
            record.update(status="refused", message=REFUSED_MESSAGE)
    record["seconds"] = round(time.perf_counter() - t0, 3)
    return record


def subtract_offset(image, offset: int):
    """``image - offset`` as int16, clipped to [-1024, 32767], with the geometry kept."""
    import SimpleITK as sitk

    arr = sitk.GetArrayViewFromImage(image).astype(np.int32)
    arr -= int(offset)
    np.clip(arr, HU_FLOOR, np.iinfo(np.int16).max, out=arr)
    out = sitk.GetImageFromArray(arr.astype(np.int16))
    out.CopyInformation(image)
    return out


def apply(info: dict, canonical: Path, job_dir: Path) -> dict:
    """Run the check for a CT intake record, rewrite ``canonical`` when corrected, record ``info["hu_check"]``.

    On refusal the intake record is written to ``job_dir / "intake.json"`` (so the refusal is on record) and
    ``ValueError(REFUSED_MESSAGE)`` is raised.
    """
    precheck = info.pop("_hu_precheck", None)  # measured on the in-memory image by intake._write_canonical
    if info.get("modality", "CT") != "CT":
        info["hu_check"] = {"status": "not_applicable"}
        return info["hu_check"]
    import SimpleITK as sitk

    image = None
    if precheck is None:  # callers that did not go through intake._write_canonical
        image = sitk.ReadImage(str(canonical))
        precheck = check(image, dicom=info.get("adapter") == "dicom-series")
    record = precheck
    info["hu_check"] = record
    if record["status"] == "corrected":
        # rare path (volume files stored as HU + offset): read back once and rewrite the corrected volume
        image = image if image is not None else sitk.ReadImage(str(canonical))
        sitk.WriteImage(subtract_offset(image, record["offset"]), str(canonical), True)
        info["intensity_units"] = f"HU (constant offset of {record['offset']} removed at intake)"
        info.setdefault("conversion_history", []).append({
            "operation": f"subtract constant intensity offset {record['offset']} (stored values were HU + offset); "
                         f"int16, clipped at {HU_FLOOR}",
            "resampled": False,
        })
    elif record["status"] == "refused":
        (job_dir / "intake.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
        raise ValueError(REFUSED_MESSAGE)
    return record


def notices(intake: dict | None) -> list[str]:
    """Plain-language notices from an intake record for the preview / final manifests."""
    hc = (intake or {}).get("hu_check") or {}
    return [hc["notice"]] if hc.get("status") == "corrected" and hc.get("notice") else []
