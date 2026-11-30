"""HU check at intake (ANN-61). Synthetic phantoms only, generated in the test."""

from __future__ import annotations

import json
import os
import tempfile
import zipfile

import numpy as np
import pydicom
import pytest
import SimpleITK as sitk
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

os.environ.setdefault("CTAPP_DATA", tempfile.mkdtemp(prefix="ctapp-test-"))

from emgmirror.ct.phantom import make_phantom  # noqa: E402
from emgmirror.ctapp import hu_check, intake  # noqa: E402
from emgmirror.ctapp import server  # noqa: E402

JOB = "0123456789abcdef01234567"


@pytest.fixture(scope="module")
def phantom():
    return make_phantom()


@pytest.fixture(scope="module")
def hu(phantom):
    return sitk.GetArrayFromImage(phantom.image).astype(np.int32)


def _image(arr, ref):
    img = sitk.GetImageFromArray(arr)
    img.CopyInformation(ref)
    return img


def _offset(hu, offset):
    """HU + offset stored unsigned (air clipped at 0), as the bundled demo CT was."""
    return np.clip(hu + offset, 0, 65535).astype(np.uint16)


# ------------------------------------------------------------------ check()
def test_plain_hu_is_ok(phantom):
    r = hu_check.check(phantom.image)
    assert r["status"] == "ok" and "offset" not in r
    m = r["measured"]["0"]
    assert m["fits"] and m["air"]["ok"] and m["fat"]["ok"] and m["muscle"]["ok"] and m["cortical"]["ok"]
    assert r["candidates_tested"] == [0]  # HU data has negative values: no offset is even considered


@pytest.mark.parametrize("offset", [1000, 1024])
def test_constant_offset_is_corrected(phantom, hu, offset):
    r = hu_check.check(_image(_offset(hu, offset), phantom.image))
    assert r["status"] == "corrected" and r["offset"] == offset
    assert r["notice"] == hu_check.CORRECTED_NOTICE
    assert not r["measured"]["0"]["fits"] and r["measured"][str(offset)]["fits"]


def test_random_scaling_is_refused(phantom, hu):
    r = hu_check.check(_image((hu * 0.5 + 300).astype(np.int16), phantom.image))
    assert r["status"] == "refused" and r["message"] == hu_check.REFUSED_MESSAGE
    assert not any(m["fits"] for m in r["measured"].values())


def test_subtract_offset_keeps_int16_geometry_and_floor(phantom, hu):
    out = hu_check.subtract_offset(_image(_offset(hu, 1024), phantom.image), 1024)
    arr = sitk.GetArrayFromImage(out)
    assert arr.dtype == np.int16 and arr.min() >= -1024
    assert out.GetSpacing() == phantom.image.GetSpacing() and out.GetOrigin() == phantom.image.GetOrigin()
    inside = hu > -1024
    assert np.array_equal(arr[inside], hu[inside])


def test_large_volume_is_fast():
    nz, ny, nx = 600, 512, 512
    arr = np.full((nz, ny, nx), 0, np.uint16)  # HU + 1000, air clipped at 0
    y, x = np.ogrid[:ny, :nx]
    e = ((x - 256) / 200.0) ** 2 + ((y - 256) / 170.0) ** 2
    plane = np.zeros((ny, nx), np.uint16)
    plane[e <= 1] = 900
    plane[e <= 0.8] = 1050
    plane[(x - 256) ** 2 + (y - 256) ** 2 <= 900] = 2300
    plane = (plane + np.random.default_rng(0).integers(0, 20, (ny, nx))).astype(np.uint16)
    plane[e > 1] = 0
    arr[:] = plane
    r = hu_check.check(sitk.GetImageFromArray(arr))
    assert r["status"] == "corrected" and r["offset"] == 1000
    assert r["seconds"] < 1.0


# ------------------------------------------------------------------ intake
def _write_nifti(path, arr, ref):
    sitk.WriteImage(_image(arr, ref), str(path), True)


def test_intake_records_ok_and_leaves_volume(tmp_path, phantom, hu):
    _write_nifti(tmp_path / "upload.nii.gz", hu.astype(np.int16), phantom.image)
    info = intake.normalize_upload(tmp_path / "upload.nii.gz", tmp_path, tmp_path / "ct.nii.gz", 10**9)
    assert info["hu_check"]["status"] == "ok"
    assert json.loads((tmp_path / "intake.json").read_text())["hu_check"]["status"] == "ok"
    assert np.array_equal(sitk.GetArrayFromImage(sitk.ReadImage(str(tmp_path / "ct.nii.gz"))), hu)


@pytest.mark.parametrize("offset", [1000, 1024])
def test_intake_corrects_offset(tmp_path, phantom, hu, offset):
    _write_nifti(tmp_path / "upload.nii.gz", _offset(hu, offset), phantom.image)
    info = intake.normalize_upload(tmp_path / "upload.nii.gz", tmp_path, tmp_path / "ct.nii.gz", 10**9)
    rec = json.loads((tmp_path / "intake.json").read_text())["hu_check"]
    assert rec["status"] == "corrected" and rec["offset"] == offset
    assert set(rec["measured"][str(offset)]) >= {"air", "fat", "muscle", "cortical"}
    out = sitk.ReadImage(str(tmp_path / "ct.nii.gz"))
    arr = sitk.GetArrayFromImage(out)
    assert out.GetPixelID() == sitk.sitkInt16 and arr.min() >= -1024
    kept = hu >= max(-offset, -1024)  # values the unsigned storage did not clip
    assert np.array_equal(arr[kept], hu[kept])
    assert info["conversion_history"][-1]["operation"].startswith(f"subtract constant intensity offset {offset}")
    assert hu_check.notices(info) == [hu_check.CORRECTED_NOTICE]
    assert (tmp_path / "upload.nii.gz").exists()  # the original upload is retained unchanged


def test_intake_refuses_non_hu(tmp_path, phantom, hu):
    _write_nifti(tmp_path / "upload.nii.gz", (hu * 0.5 + 300).astype(np.int16), phantom.image)
    with pytest.raises(ValueError) as exc:
        intake.normalize_upload(tmp_path / "upload.nii.gz", tmp_path, tmp_path / "ct.nii.gz", 10**9)
    assert str(exc.value) == hu_check.REFUSED_MESSAGE
    assert json.loads((tmp_path / "intake.json").read_text())["hu_check"]["status"] == "refused"


def test_mr_is_not_applicable(tmp_path, phantom, hu):
    _write_nifti(tmp_path / "upload.nii.gz", (hu * 0.5 + 300).astype(np.int16), phantom.image)
    info = intake.normalize_upload(tmp_path / "upload.nii.gz", tmp_path, tmp_path / "ct.nii.gz", 10**9,
                                   modality_hint="MR")
    assert info["hu_check"] == {"status": "not_applicable"}


def _write_dicom_zip(root, hu, ref, dst):
    """Unsigned stored values with RescaleIntercept -1024, as scanners write them."""
    root.mkdir(parents=True)
    uid = generate_uid()
    sx, sy, sz = ref.GetSpacing()
    ox, oy, oz = ref.GetOrigin()
    for k, plane in enumerate(hu):
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
        meta.MediaStorageSOPInstanceUID = generate_uid()
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = Dataset()
        ds.file_meta = meta
        ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
        ds.Modality, ds.SeriesInstanceUID, ds.SeriesNumber = "CT", uid, 2
        ds.SeriesDescription = "synthetic phantom"
        ds.Rows, ds.Columns = plane.shape
        ds.PixelSpacing, ds.SliceThickness = [sy, sx], sz
        ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        ds.ImagePositionPatient = [ox, oy, oz + k * sz]
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated = ds.BitsStored = 16
        ds.HighBit, ds.PixelRepresentation = 15, 0
        ds.RescaleSlope, ds.RescaleIntercept = 1.0, -1024.0
        ds.PixelData = (plane + 1024).astype(np.uint16).tobytes()
        ds.save_as(root / f"im{k:04d}.dcm", enforce_file_format=True)
    with zipfile.ZipFile(dst, "w") as zf:
        for p in sorted(root.iterdir()):
            zf.write(p, p.name)
    return dst


def test_dicom_zip_is_ok_and_unchanged(tmp_path, phantom, hu):
    job = tmp_path / "job"
    job.mkdir()
    up = _write_dicom_zip(tmp_path / "src", hu, phantom.image, job / "upload.zip")
    info = intake.normalize_upload(up, job, job / "ct.nii.gz", 10**9)
    assert info["adapter"] == "dicom-series"
    assert info["hu_check"]["status"] == "ok" and info["hu_check"]["candidates_tested"] == [0]
    assert np.array_equal(sitk.GetArrayFromImage(sitk.ReadImage(str(job / "ct.nii.gz"))), hu)


def test_dicom_is_never_corrected_or_refused():
    arr = np.full((40, 40, 40), 1000, np.uint16)  # looks offset, but DICOM rescale is already applied
    r = hu_check.check(sitk.GetImageFromArray(arr), dicom=True)
    assert r["status"] == "not_verified" and r["candidates_tested"] == [0]


# ------------------------------------------------------------------ server pipeline
@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "JOBS", tmp_path)
    return tmp_path


def _fake_run(seen):
    def fake_run(cmd, job, d, ok_if=None, env=None):
        if "emgmirror.ctseg" in cmd:
            seen["preview"] = json.loads((d / "result" / "preview.json").read_text())
            seg = d / "seg"
            seg.mkdir(exist_ok=True)
            ct = sitk.ReadImage(str(d / "ct.nii.gz"))
            seen["ct_min"] = float(sitk.GetArrayViewFromImage(ct).min())
            labels = sitk.Cast(ct > 500, sitk.sitkUInt8)
            labels.CopyInformation(ct)
            sitk.WriteImage(labels, str(seg / "labels.nii.gz"), True)
            (seg / "labels.json").write_text(json.dumps({"labels": [], "qc": {}}))
            (seg / "provenance.json").write_text(json.dumps({"plan": {}, "models": []}))
        else:
            res = d / "result"
            (res / "manifest.json").write_text(json.dumps({"version": 1, "structures": [],
                                                           "combined": {"web": "combined_web.glb"}}))
    return fake_run


def _job(jobs, arr, ref):
    d = jobs / JOB
    d.mkdir()
    _write_nifti(d / "upload.nii.gz", arr, ref)
    server._status(d, state="queued", step="received")
    return d


def test_server_records_correction_and_notice_reaches_manifests(jobs, monkeypatch, phantom, hu):
    seen: dict = {}
    monkeypatch.setattr(server, "_run", _fake_run(seen))
    d = _job(jobs, _offset(hu, 1000), phantom.image)
    server._process(JOB)
    st = json.loads((d / "status.json").read_text())
    assert st["state"] == "done", st
    assert json.loads((d / "intake.json").read_text())["hu_check"]["status"] == "corrected"
    assert seen["ct_min"] < -900  # segmentation received HU
    assert seen["preview"]["warnings"] == [hu_check.CORRECTED_NOTICE]
    assert seen["preview"]["intake"]["hu_check"]["offset"] == 1000
    m = json.loads((d / "result" / "manifest.json").read_text())
    assert m["warnings"] == [hu_check.CORRECTED_NOTICE]
    assert m["intake"]["hu_check"]["status"] == "corrected"
    assert sitk.GetArrayViewFromImage(sitk.ReadImage(str(d / "result" / "ct.nii.gz"))).min() >= -1024


def test_server_ok_scan_has_no_notice(jobs, monkeypatch, phantom, hu):
    seen: dict = {}
    monkeypatch.setattr(server, "_run", _fake_run(seen))
    d = _job(jobs, hu.astype(np.int16), phantom.image)
    server._process(JOB)
    assert json.loads((d / "status.json").read_text())["state"] == "done"
    assert seen["preview"]["warnings"] == []
    m = json.loads((d / "result" / "manifest.json").read_text())
    assert "warnings" not in m and m["intake"]["hu_check"]["status"] == "ok"


def test_server_refusal_is_plain_and_runs_nothing(jobs, monkeypatch, phantom, hu):
    def no_run(*a, **k):
        raise AssertionError("no subprocess may run for a refused scan")

    monkeypatch.setattr(server, "_run", no_run)
    d = _job(jobs, (hu * 0.5 + 300).astype(np.int16), phantom.image)
    server._process(JOB)
    st = json.loads((d / "status.json").read_text())
    assert st["state"] == "failed" and st["error"] == hu_check.REFUSED_MESSAGE
    assert json.loads((d / "intake.json").read_text())["hu_check"]["status"] == "refused"
    assert not (d / "result" / "preview.json").exists()
