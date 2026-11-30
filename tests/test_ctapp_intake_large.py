"""Large thin-slice uploads (ANN-25): intake memory budget, measured cost, and display copies.

Synthetic data only. Size and budget logic is tested from headers (no pixels are allocated); one moderate
512x512x120 DICOM study runs through intake end to end and checks its measured memory against the estimate.
"""
from __future__ import annotations

import io
import json
import os
import struct
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import numpy as np
import pydicom
import pytest
import SimpleITK as sitk
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

os.environ.setdefault("CTAPP_DATA", tempfile.mkdtemp(prefix="ctapp-test-"))

from emgmirror.ctapp import intake  # noqa: E402
from emgmirror.ctapp import server  # noqa: E402

THIN = (512, 512, 1500)  # ~393M voxels: a long thin-slice orthopaedic CT
TYPICAL = (512, 512, 700)  # ~183M voxels: rejected by the previous 2 GiB / 24 B-per-voxel cap


def nifti_header_only(path: Path, size, datatype: int = 4, bitpix: int = 16, spacing=(0.7, 0.7, 0.5)) -> Path:
    """A .nii file with a valid header and no pixel data: enough for every header-only check."""
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, 3, *size, 1, 1, 1, 1)
    struct.pack_into("<hh", hdr, 70, datatype, bitpix)
    struct.pack_into("<8f", hdr, 76, 1, *spacing, 1, 1, 1, 1)
    struct.pack_into("<f", hdr, 108, 352)
    struct.pack_into("<f", hdr, 112, 1)
    hdr[123] = 2
    struct.pack_into("<h", hdr, 254, 1)
    struct.pack_into("<4f", hdr, 280, spacing[0], 0, 0, 0)
    struct.pack_into("<4f", hdr, 296, 0, spacing[1], 0, 0)
    struct.pack_into("<4f", hdr, 312, 0, 0, spacing[2], 0)
    hdr[344:348] = b"n+1\0"
    path.write_bytes(bytes(hdr))
    return path


def write_ct_dicom_zip(dst: Path, nz: int, n: int = 512, *, series_number: int = 2, description: str = "Bone 0.5",
                       kernel: str = "FC30", spacing=(0.7, 0.7, 0.5), zf: zipfile.ZipFile | None = None,
                       prefix: str = "s", skip=()) -> Path:
    """Synthetic CT series (uint16 stored, intercept -1024) written into a ZIP; HU of slice k is known."""
    uid = generate_uid()
    yy, xx = np.mgrid[0:n, 0:n]
    body = ((xx - n / 2) ** 2 / (0.4 * n) ** 2 + (yy - n / 2) ** 2 / (0.3 * n) ** 2) < 1
    own = zf is None
    zf = zf or zipfile.ZipFile(dst, "w", zipfile.ZIP_STORED)
    try:
        for k in range(nz):
            if k in skip:
                continue
            hu = np.where(body, 40, -1000).astype(np.int32)
            hu[(xx - n / 2) ** 2 + (yy - n / 2) ** 2 < (0.06 * n + k % 7) ** 2] = 900 + k
            meta = FileMetaDataset()
            meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
            meta.MediaStorageSOPInstanceUID = generate_uid()
            meta.TransferSyntaxUID = ExplicitVRLittleEndian
            ds = Dataset()
            ds.file_meta = meta
            ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
            ds.Modality, ds.SeriesInstanceUID, ds.SeriesNumber = "CT", uid, series_number
            ds.SeriesDescription, ds.ConvolutionKernel = description, kernel
            ds.Rows = ds.Columns = n
            ds.PixelSpacing = [float(spacing[1]), float(spacing[0])]
            ds.SliceThickness = float(spacing[2])
            ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
            ds.ImagePositionPatient = [-150.0, -120.0, 40.0 + k * spacing[2]]
            ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
            ds.BitsAllocated = ds.BitsStored = 16
            ds.HighBit, ds.PixelRepresentation = 15, 0
            ds.RescaleSlope, ds.RescaleIntercept = 1.0, -1024.0
            ds.PixelData = (hu + 1024).astype(np.uint16).tobytes()
            buf = io.BytesIO()
            ds.save_as(buf, enforce_file_format=True)
            zf.writestr(f"{prefix}/{k:05d}", buf.getvalue())
    finally:
        if own:
            zf.close()
    return dst


# ------------------------------------------------------------------ budget and measured cost
def test_default_budget_accepts_thin_slice_studies():
    if "CTAPP_MAX_INPUT_VOXELS" not in os.environ:
        assert intake.MAX_INPUT_VOXELS is None  # no voxel cap by default
    for size in (TYPICAL, THIN):
        dicom_est = intake._check_volume_size(size, "DICOM", copies=intake.DICOM_INTAKE_COPIES)
        file_est = intake._check_volume_size(size, "NIfTI")
        assert dicom_est["estimate_bytes_per_voxel"] == 3
        assert file_est["estimate_bytes_per_voxel"] == intake.ESTIMATED_WORKING_BYTES_PER_VOXEL == 5
        assert file_est["estimated_working_bytes"] <= intake.MAX_WORKING_BYTES


def test_old_flat_estimate_rejected_the_typical_thin_slice_ct():
    # the regression this issue fixes: 24 bytes/voxel within 2 GiB capped the input at 89.48M voxels
    assert (2 * 1024**3) // 24 < 512 * 512 * 700


def test_default_budget_is_sized_for_the_worker(monkeypatch):
    if "CTAPP_MAX_WORKING_BYTES" not in os.environ:
        assert intake.MAX_WORKING_BYTES == 4 * 1024**3  # an eighth of the 32 GiB Cloud Run worker


def test_float_volumes_are_budgeted_by_pixel_size():
    assert intake.bytes_per_voxel(1) < intake.bytes_per_voxel(2) < intake.bytes_per_voxel(4) < intake.bytes_per_voxel(8)
    assert intake.bytes_per_voxel(8) == 17
    assert intake.bytes_per_voxel(2, intake.DICOM_INTAKE_COPIES) == 3


def test_configured_budget_is_enforced_with_an_actionable_message(monkeypatch):
    monkeypatch.setattr(intake, "MAX_WORKING_BYTES", 1024**3)
    with pytest.raises(ValueError, match="raise CTAPP_MAX_WORKING_BYTES") as err:
        intake._check_volume_size(THIN, "The volume")
    assert "512 x 512 x 1500" in str(err.value) and "thicker-slice" in str(err.value)


def test_optional_voxel_cap(monkeypatch):
    monkeypatch.setattr(intake, "MAX_INPUT_VOXELS", 1000)
    with pytest.raises(ValueError, match="voxel cap is 1,000"):
        intake._check_volume_size((11, 10, 10), "The volume")


def test_header_only_oversized_volume_is_rejected_before_reading_pixels(tmp_path, monkeypatch):
    up = nifti_header_only(tmp_path / "upload.nii", THIN)  # claims 786 MB of pixels, holds none
    monkeypatch.setattr(intake, "MAX_WORKING_BYTES", 1024**3)
    with pytest.raises(ValueError, match="estimated working memory"):
        intake.normalize_upload(up, tmp_path, tmp_path / "ct.nii.gz", 10**9)
    assert not (tmp_path / "ct.nii.gz").exists()


def test_header_only_thin_slice_volume_passes_the_default_budget(tmp_path):
    up = nifti_header_only(tmp_path / "upload.nii", THIN)
    listing = intake.list_candidates(up, tmp_path, 10**9)
    entry = listing["candidates"][0]
    assert entry["usable"], entry["problems"]
    assert entry["dimensions_xyz"] == list(THIN) and entry["pixel_type"] == "16-bit signed integer"


def test_header_only_float64_volume_costs_more(tmp_path, monkeypatch):
    up = nifti_header_only(tmp_path / "upload.nii", (512, 512, 300), datatype=64, bitpix=64)
    monkeypatch.setattr(intake, "MAX_WORKING_BYTES", 1024**3)  # int16 would fit (0.37 GiB); float64 does not
    entry = intake.list_candidates(up, tmp_path, 10**9)["candidates"][0]
    assert not entry["usable"] and "estimated working memory is 1.25 GiB" in entry["problems"][0]


@pytest.mark.parametrize("size,comps,msg", [((8, 8, 8, 3), 1, "time series"), ((8, 8), 1, "2D image")])
def test_non_3d_volumes_give_actionable_errors(tmp_path, size, comps, msg):
    img = sitk.Image(list(size), sitk.sitkInt16)
    sitk.WriteImage(img, str(tmp_path / "upload.nii.gz"))
    with pytest.raises(ValueError, match=msg):
        intake.normalize_upload(tmp_path / "upload.nii.gz", tmp_path, tmp_path / "ct.nii.gz", 10**9)


def test_vector_volume_gives_actionable_error(tmp_path):
    img = sitk.Image([8, 8, 8], sitk.sitkVectorUInt8, 3)
    sitk.WriteImage(img, str(tmp_path / "upload.nrrd"))
    with pytest.raises(ValueError, match="scalar"):
        intake.normalize_upload(tmp_path / "upload.nrrd", tmp_path, tmp_path / "ct.nii.gz", 10**9)


# ------------------------------------------------------------------ moderate study end to end
def _rss() -> int:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="needs /proc for the memory measurement")
def test_512x512x120_dicom_end_to_end_keeps_int16_geometry_and_memory_estimate(tmp_path):
    nz = 120
    up = write_ct_dicom_zip(tmp_path / "upload.zip", nz)
    peak, stop = [0], threading.Event()

    def monitor():
        while not stop.is_set():
            peak[0] = max(peak[0], _rss())
            time.sleep(0.002)

    base = _rss()
    t = threading.Thread(target=monitor, daemon=True)
    t.start()
    try:
        info = intake.normalize_upload(up, tmp_path, tmp_path / "ct.nii.gz", 10**10)
    finally:
        stop.set()
        t.join()
    voxels = 512 * 512 * nz
    measured = (peak[0] - base) / voxels
    # one int16 copy (2 B/voxel) plus buffers; the estimate (3 B/voxel for DICOM) must not under-count
    assert measured <= info["resource_estimate"]["estimate_bytes_per_voxel"], measured
    assert info["resource_estimate"]["estimate_bytes_per_voxel"] == 3
    assert info["selection"] == "auto" and info["selected_candidate"] == "2"

    out = sitk.ReadImage(str(tmp_path / "ct.nii.gz"))
    assert out.GetPixelID() == sitk.sitkInt16
    assert out.GetSize() == (512, 512, nz)
    assert np.allclose(out.GetSpacing(), (0.7, 0.7, 0.5), atol=1e-5)
    assert np.allclose(out.GetOrigin(), (-150.0, -120.0, 40.0), atol=1e-4)
    arr = sitk.GetArrayViewFromImage(out)
    assert arr[0, 0, 0] == -1000 and arr[0, 256, 256] == 900 and arr[nz - 1, 256, 256] == 900 + nz - 1
    assert arr[5, 256, 60] == 40
    assert tuple(info["canonical_dimensions_xyz"]) == (512, 512, nz)
    assert info["canonical_pixel_type"] == "16-bit signed integer"


# ------------------------------------------------------------------ display copy for the slice views
def _image(size, spacing=(0.5, 0.5, 0.5)):
    arr = np.zeros(size[::-1], np.int16)
    arr[:, size[1] // 4: 3 * size[1] // 4, :] = 1000
    img = sitk.GetImageFromArray(arr)
    img.SetSpacing(spacing)
    img.SetOrigin((5.0, -3.0, 12.0))
    return img


def test_display_volume_caps_each_axis_and_keeps_extent(tmp_path):
    img = _image((40, 30, 70))
    info = server._display_volume(img, tmp_path / "p.nii.gz", max_dim=16)
    out = sitk.ReadImage(str(tmp_path / "p.nii.gz"))
    assert info["shrink_factors_xyz"] == [3, 2, 5]
    assert all(n <= 16 for n in out.GetSize()) and out.GetPixelID() == sitk.sitkInt16
    for n, s, n2, s2 in zip(img.GetSize(), img.GetSpacing(), out.GetSize(), out.GetSpacing()):
        assert abs(n * s - n2 * s2) <= s2  # extent kept to within one output voxel (trailing remainder)
    assert server._display_volume(img, tmp_path / "q.nii.gz", max_dim=70) is None
    assert not (tmp_path / "q.nii.gz").exists()


def test_large_scan_preview_and_manifest_point_slices_at_the_display_copy(tmp_path, monkeypatch):
    import subprocess

    job = "cd" * 12
    monkeypatch.setattr(server, "JOBS", tmp_path)
    monkeypatch.setattr(server, "DISPLAY_MAX_DIM", 16)
    d = tmp_path / job
    d.mkdir()
    sitk.WriteImage(_image((20, 18, 40)), str(d / "upload.nii.gz"), True)
    server._status(d, state="queued", step="received")

    def fake_run(cmd, **kw):
        if "emgmirror.ctseg" in cmd:
            seg = cmd[cmd.index("--out") + 1]
            os.makedirs(seg, exist_ok=True)
            ref = sitk.ReadImage(cmd[cmd.index("--input") + 1])
            lab = sitk.Cast(ref > 500, sitk.sitkUInt8)
            sitk.WriteImage(lab, os.path.join(seg, "labels.nii.gz"), True)
            for name, doc in (("labels.json", {"labels": [], "qc": {}}), ("provenance.json", {"plan": {}})):
                with open(os.path.join(seg, name), "w") as fh:
                    json.dump(doc, fh)
        else:
            res = cmd[-2]
            os.makedirs(res, exist_ok=True)
            with open(os.path.join(res, "manifest.json"), "w") as fh:
                json.dump({"version": 1, "structures": [], "combined": {"web": "model.glb"}}, fh)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    server._process(job)
    assert json.loads((d / "status.json").read_text())["state"] == "done"
    res = d / "result"
    p = json.loads((res / "preview.json").read_text())
    assert p["volumes"]["ct_preview"] == "ct_preview.nii.gz"
    assert p["display_volume"]["shrink_factors_xyz"] == [2, 2, 3]
    m = json.loads((res / "manifest.json").read_text())
    assert m["volumes"]["ct"] == "ct.nii.gz" and m["volumes"]["labels"] == "labels.nii.gz"  # full resolution kept
    assert m["volumes"]["ct_preview"] == "ct_preview.nii.gz" and m["volumes"]["labels_preview"] == "labels_preview.nii.gz"
    full = sitk.ReadImage(str(res / "ct.nii.gz"))
    assert full.GetSize() == (20, 18, 40)
    small = sitk.ReadImage(str(res / "ct_preview.nii.gz"))
    labels = sitk.ReadImage(str(res / "labels_preview.nii.gz"))
    assert labels.GetSize() == small.GetSize() == (10, 9, 13)
    assert np.allclose(labels.GetOrigin(), small.GetOrigin()) and np.allclose(labels.GetSpacing(), small.GetSpacing())
    assert m["processing"]["geometry"]["slice_view_volume"] == "ct_preview.nii.gz"


def test_small_scan_has_no_display_copy(tmp_path, monkeypatch):
    job = "ef" * 12
    monkeypatch.setattr(server, "JOBS", tmp_path)
    d = tmp_path / job
    (d / "result").mkdir(parents=True)
    sitk.WriteImage(_image((20, 18, 40)), str(d / "ct.nii.gz"), True)
    server._status(d, state="running", step="reading")
    server._write_preview(job, d, d / "ct.nii.gz", time.time())
    p = json.loads((d / "result" / "preview.json").read_text())
    assert p["volumes"] == {"ct": "ct.nii.gz", "ct_render": "ct_render.nii.gz"}
    assert not (d / "result" / "ct_preview.nii.gz").exists()
