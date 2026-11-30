"""Input adapters for CT app uploads.

Each adapter resolves an upload package to one scalar 3D volume, then writes a
canonical NIfTI volume while preserving the physical geometry reported by the
reader. The original upload remains alongside the derived volume.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import threading
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Tuple

import SimpleITK as sitk

VOLUME_SUFFIXES = (".nii.gz", ".nii", ".nrrd", ".nhdr", ".mha", ".mhd", ".hdr")
DIRECT_SUFFIXES = (".nii.gz", ".nii", ".nrrd", ".mha")
UPLOAD_SUFFIXES = (*DIRECT_SUFFIXES, ".nhdr", ".mhd", ".hdr", ".zip")
# Intake memory, measured (ANN-25): peak resident growth of normalize_upload on synthetic int16 studies of
# 512x512x120 and 512x512x400 voxels, linear in the voxel count:
#   DICOM ZIP          ~2.2-2.4 bytes/voxel: slices are decoded one at a time straight into the int16
#                       SimpleITK image (one full copy); the NIfTI writer streams from it; the canonical file
#                       is checked from its header only.
#   NIfTI/NRRD/MHA     ~4.0-4.1 bytes/voxel: the ITK reader holds its file buffer and the image (two copies).
# The estimate is ``copies x pixel bytes + 1`` per voxel (1 byte/voxel covers codec and per-slice buffers):
# 3 bytes/voxel for int16 DICOM, 5 for an int16 volume file, more for float volume files.
DICOM_INTAKE_COPIES = 1
VOLUME_INTAKE_COPIES = 2
INTAKE_FIXED_BYTES_PER_VOXEL = 1
# The default budget is 4 GiB on the 32 GiB Cloud Run worker (deploy/ctapp/README.md). A 512x512x1500 int16
# study needs ~1.1 GiB (DICOM) to ~1.8 GiB (NIfTI) at intake. The budget stays at an eighth of the worker
# because later full-resolution steps run in other processes with several copies (the preview reads one
# copy; ctseg's QC takes a float64 copy, 8 bytes/voxel; TotalSegmentator resamples a float copy). It admits
# ~1.43 billion voxels from DICOM and ~859 million from an int16 volume file (512x512x3276).
# Raise CTAPP_MAX_WORKING_BYTES only together with the worker's memory.
MAX_WORKING_BYTES = int(os.environ.get("CTAPP_MAX_WORKING_BYTES", str(4 * 1024**3)))
# Worst case for an int16 volume (a volume file); DICOM series are estimated at 3 bytes/voxel.
ESTIMATED_WORKING_BYTES_PER_VOXEL = VOLUME_INTAKE_COPIES * 2 + INTAKE_FIXED_BYTES_PER_VOXEL
# Optional additional voxel cap for deployments that already configure one (unset: no voxel cap).
MAX_INPUT_VOXELS: int | None = (
    int(os.environ["CTAPP_MAX_INPUT_VOXELS"]) if os.environ.get("CTAPP_MAX_INPUT_VOXELS") else None
)


def bytes_per_voxel(pixel_bytes: int = 2, copies: int = VOLUME_INTAKE_COPIES) -> int:
    """Estimated intake bytes per voxel for ``copies`` full copies of a ``pixel_bytes`` scalar (measured above)."""
    return copies * pixel_bytes + INTAKE_FIXED_BYTES_PER_VOXEL


def _check_volume_size(
    size: tuple[int, ...], source: str, pixel_bytes: int = 2, copies: int = VOLUME_INTAKE_COPIES
) -> dict:
    voxels = math.prod(size)
    per_voxel = bytes_per_voxel(pixel_bytes, copies)
    estimated = voxels * per_voxel
    if (MAX_INPUT_VOXELS is not None and voxels > MAX_INPUT_VOXELS) or estimated > MAX_WORKING_BYTES:
        cap = f" and the voxel cap is {MAX_INPUT_VOXELS:,}" if MAX_INPUT_VOXELS is not None else ""
        raise ValueError(
            f"{source} has {voxels:,} voxels ({' x '.join(str(int(v)) for v in size)}); estimated working memory "
            f"is {estimated / 1024**3:.2f} GiB but the configured budget is "
            f"{MAX_WORKING_BYTES / 1024**3:.2f} GiB{cap}. The original upload is retained. "
            "Upload a smaller series (for example a thicker-slice reconstruction or a cropped region), or run on "
            "a worker with more memory and raise CTAPP_MAX_WORKING_BYTES."
        )
    return {
        "voxel_count": voxels,
        "estimated_working_bytes": estimated,
        "working_memory_budget_bytes": MAX_WORKING_BYTES,
        "estimate_bytes_per_voxel": per_voxel,
        "pixel_bytes": pixel_bytes,
        "estimate_scope": (
            "intake-side buffers (one decoded copy plus codec buffers, measured); excludes the preview, "
            "segmentation and meshing, which run later with their own memory"
        ),
    }


def _pixel_bytes(pixel_id: int) -> int:
    """Bytes per scalar pixel of a SimpleITK pixel ID."""
    probe = sitk.Image([1, 1], pixel_id)
    return int(sitk.GetArrayViewFromImage(probe).itemsize)


def upload_suffix(name: str) -> str | None:
    low = name.lower()
    return next((suffix for suffix in UPLOAD_SUFFIXES if low.endswith(suffix)), None)


def _safe_extract(archive: Path, destination: Path, max_bytes: int, max_files: int = 100_000) -> list[Path]:
    """Extract a ZIP without path traversal, symlinks, duplicate paths, or unbounded expansion."""
    destination.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    seen: set[Path] = set()
    with zipfile.ZipFile(archive) as zf:
        members = [info for info in zf.infolist() if not info.is_dir()]
        if len(members) > max_files or sum(info.file_size for info in members) > max_bytes:
            raise ValueError("The archive expands beyond the supported size or file-count limit.")
        total = 0
        for info in members:
            raw = info.filename.replace("\\", "/")
            rel = PurePosixPath(raw)
            mode = (info.external_attr >> 16) & 0o170000
            if rel.is_absolute() or any(part in ("", ".", "..") for part in rel.parts) or ":" in raw:
                raise ValueError("The ZIP contains an unsafe file path; the upload was rejected.")
            if mode == stat.S_IFLNK:
                raise ValueError("The ZIP contains a symbolic link; the upload was rejected.")
            target = destination.joinpath(*rel.parts)
            resolved = target.resolve()
            if destination.resolve() not in resolved.parents or resolved == destination.resolve():
                raise ValueError("The archive contains a path that escapes the extraction directory; upload rejected.")
            if resolved in seen:
                raise ValueError("The archive contains duplicate file paths; rename the duplicates and try again.")
            seen.add(resolved)
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zf.open(info) as src, target.open("wb") as out:
                while chunk := src.read(1 << 20):
                    written += len(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("The archive expands beyond the supported size limit.")
                    out.write(chunk)
            if written != info.file_size:
                raise ValueError("The archive contains an incomplete file.")
            extracted.append(target)
    return extracted


def _volume_candidates(paths: list[Path]) -> list[Path]:
    found = []
    for path in paths:
        low = path.name.lower()
        if any(low.endswith(suffix) for suffix in VOLUME_SUFFIXES):
            found.append(path)
    return found


def _volume_header(path: Path) -> sitk.ImageFileReader:
    """Read and validate a volume header (no pixels). Raises a plain ``ValueError`` for unusable volumes."""
    reader = sitk.ImageFileReader()
    reader.SetFileName(str(path))
    try:
        reader.ReadImageInformation()
    except RuntimeError as exc:
        raise ValueError(
            f"Could not read the uploaded volume ({path.name}): {str(exc).splitlines()[0][:180]}. "
            "Check that the file is complete and is a NIfTI, NRRD or MetaImage volume."
        ) from None
    dim, comps = reader.GetDimension(), reader.GetNumberOfComponents()
    if dim != 3 or comps != 1:
        if dim == 4 or (dim > 3 and comps == 1):
            hint = ("it looks like a time series or multi-volume file; export a single 3D volume "
                    "(one time point / one phase)")
        elif comps != 1:
            hint = "it has colour or vector pixels; export the CT as one grey-value (scalar) channel"
        else:
            hint = "a single 2D image cannot be built into 3D; upload the whole series or a 3D volume"
        raise ValueError(
            f"Expected one scalar 3D CT volume; found {dim}D with {comps} component(s): {hint}."
        )
    size = tuple(int(v) for v in reader.GetSize())
    spacing = tuple(float(v) for v in reader.GetSpacing())
    if any(v <= 0 for v in size) or any(not (v > 0 and v < 1e5) for v in spacing):
        raise ValueError(
            "The volume has invalid dimensions or voxel spacing in its header; re-export it with the scanner's "
            "spacing (a converter that drops the spacing produces this)."
        )
    return reader


def _read_volume(path: Path) -> tuple[sitk.Image, dict]:
    reader = _volume_header(path)
    size = tuple(int(v) for v in reader.GetSize())
    spacing = tuple(float(v) for v in reader.GetSpacing())
    resource_estimate = _check_volume_size(size, "The volume", _pixel_bytes(reader.GetPixelID()))
    try:
        image = reader.Execute()
    except RuntimeError as exc:
        raise ValueError(
            f"Could not load the volume pixels: {str(exc).splitlines()[0][:180]}. The file may be truncated; "
            "upload it again."
        ) from None
    low_name = path.name.lower()
    source_format = ".nii.gz" if low_name.endswith('.nii.gz') else path.suffix.lower()
    info = {
        "adapter": "simpleitk-volume",
        "source_format": source_format,
        "reader": reader.GetImageIO(),
        "dimensions_xyz": size,
        "spacing_mm_xyz": spacing,
        "origin_mm": tuple(float(v) for v in image.GetOrigin()),
        "direction": tuple(float(v) for v in image.GetDirection()),
        "coordinate_frame": "reader-defined physical coordinates",
        "intensity_units": "unknown; retained from source volume",
        "resource_estimate": resource_estimate,
    }
    return image, info


def _validate_sidecars(path: Path, package_root: Path) -> None:
    """Ensure detached pixel data referenced by a header stays inside the extracted package."""
    low = path.name.lower()
    if low.endswith(".hdr"):
        expected = path.with_suffix(".img")
        if not expected.is_file():
            expected = next(
                (p for p in path.parent.iterdir()
                 if p.is_file() and p.suffix.lower() == ".img" and p.stem.lower() == path.stem.lower()),
                expected,
            )
        if not expected.is_file() or package_root.resolve() not in expected.resolve().parents:
            raise ValueError("The NIfTI/Analyze header needs its paired .img file in the same upload package.")
        return
    if not (low.endswith((".mhd", ".nhdr", ".nrrd"))):
        return
    try:
        with path.open("rb") as stream:
            header = stream.read(65536).decode("latin-1")
    except OSError as exc:
        raise ValueError(f"Could not read the image header: {exc}") from None
    for line in header.splitlines():
        stripped = line.strip()
        low_line = stripped.lower()
        if low_line.startswith("elementdatafile"):
            value = stripped.split("=", 1)[-1].strip()
        elif low_line.startswith("data file:"):
            value = stripped.split(":", 1)[-1].strip()
        else:
            continue
        if value.upper() == "LOCAL":
            if low.endswith(".mhd"):
                raise ValueError("MetaImage LOCAL payloads must be uploaded as a single .mha file.")
            continue
        if value.upper().startswith(("LIST", "%")):
            raise ValueError("This multi-file image layout is not supported yet; upload a single paired data file.")
        rel = PurePosixPath(value.replace("\\", "/"))
        if rel.is_absolute() or ":" in value or any(part in ("", ".", "..") for part in rel.parts):
            raise ValueError("The image header references data outside its package; the upload was rejected.")
        data = path.parent.joinpath(*rel.parts).resolve()
        if package_root.resolve() not in data.parents or not data.is_file():
            raise ValueError("The image header's paired data file is missing from the upload package.")

# ---------------------------------------------------------------------------
# Upload package preparation and the candidate listing (series picker)
# ---------------------------------------------------------------------------

PACKAGE_DIR = "input_package"
PACKAGE_INDEX = "input_package.json"
_PREPARE_LOCK = threading.Lock()
_SCAN_CACHE: Dict[str, list] = {}
_MASK_NAME = re.compile(r"(mask|seg|label|roi|annot)", re.I)
_LOADABLE_MODALITIES = ("CT", "MR")


def prepare_package(upload: Path, job_dir: Path, max_expanded_bytes: int) -> Tuple[List[Path], Path]:
    """Extract a ZIP upload once into ``job_dir/input_package`` and return ``(extracted paths, package root)``.

    The series listing (before processing starts) and intake share the extraction: a later call reuses it.
    Non-ZIP uploads have no package: ``([], job_dir)``.
    """
    if upload_suffix(upload.name) != ".zip":
        return [], job_dir
    root = job_dir / PACKAGE_DIR
    index = job_dir / PACKAGE_INDEX
    with _PREPARE_LOCK:
        if index.is_file():
            rels = json.loads(index.read_text(encoding="utf-8"))
            paths = [root.joinpath(*PurePosixPath(r).parts) for r in rels]
            if all(p.is_file() for p in paths):
                return paths, root
        if root.exists():
            shutil.rmtree(root)
        try:
            extracted = _safe_extract(upload, root, max_expanded_bytes)
        except (zipfile.BadZipFile, EOFError):
            raise ValueError("The ZIP file is damaged or incomplete; create it again and upload it again.") from None
        index.write_text(json.dumps([p.relative_to(root).as_posix() for p in extracted]), encoding="utf-8")
    return extracted, root


def _scan(package_root: Path) -> list:
    """DICOM series under the package, read once per intake or listing call (headers only)."""
    from emgmirror.ct import dicom

    key = str(package_root.resolve())
    if key not in _SCAN_CACHE:
        _SCAN_CACHE[key] = dicom.scan_series(package_root)
    return _SCAN_CACHE[key]


def _series_ids(series: list) -> List[str]:
    """Stable ids for the series picker: the series number, with ``-2``, ``-3`` ... when numbers repeat."""
    seen: Dict[int, int] = {}
    ids = []
    for s in series:
        seen[s.number] = seen.get(s.number, 0) + 1
        ids.append(str(s.number) if seen[s.number] == 1 else f"{s.number}-{seen[s.number]}")
    return ids


def _loaded_slices(s) -> int:
    return max((len(k) for k in s.stacks), default=0)


def _dicom_candidate(s, sid: str, default) -> dict:
    modality = (s.modality or "").strip().upper()
    problems = list(s.problems)
    usable = bool(s.volumetric and s.slice_spacing and modality in _LOADABLE_MODALITIES)
    if modality not in _LOADABLE_MODALITIES:
        problems.append(f"modality {modality or 'unknown'} is not processed (CT or MR only)")
    if usable:
        try:
            _check_volume_size((int(s.cols), int(s.rows), _loaded_slices(s)), f"Series {s.number}",
                               copies=DICOM_INTAKE_COPIES)
        except ValueError as exc:
            usable = False
            problems.append(str(exc))
    return {
        "id": sid,
        "series_number": int(s.number),
        "description": s.description or None,
        "kernel": s.kernel or None,
        "modality": modality or None,
        "rows": int(s.rows),
        "cols": int(s.cols),
        "slices": int(s.n_slices),
        "loaded_slices": _loaded_slices(s),
        "slice_thickness_mm": s.slice_thickness_tag,
        "slice_spacing_mm": round(abs(float(s.slice_spacing)), 4) if s.slice_spacing else None,
        "pixel_spacing_mm": [float(s.pixel_spacing[1]), float(s.pixel_spacing[0])],
        "orientation": s.orientation,
        "usable": usable,
        "default": s is default,
        "problems": problems,
    }


def _explain_no_series(message: str, series: list) -> str:
    """Add what was found to a 'no loadable series' error so the user knows what to re-export."""
    from emgmirror.ctapp.modality import XRAY_MESSAGE

    if message == XRAY_MESSAGE or not series:
        return message
    found = []
    for s in series[:8]:
        what = f"series {s.number} ({s.modality or 'unknown modality'}, {s.n_slices} slices"
        what += f", '{s.description}')" if s.description else ")"
        found.append(f"{what}: {'; '.join(s.problems) or 'not a volume'}")
    more = f" and {len(series) - 8} more" if len(series) > 8 else ""
    return (f"{message.rstrip('.')}. Found {'; '.join(found)}{more}. Export the complete thin-slice series "
            "(every slice of one reconstruction) and upload it again.")


def _resolve_dicom(series: list, selection: str | None):
    """``(series, modality, reason, how)`` for the auto policy or a user's choice by series id."""
    from emgmirror.ctapp.modality import select_dicom_series

    if selection is None:
        try:
            selected, modality, reason = select_dicom_series(series)
        except ValueError as exc:
            raise ValueError(_explain_no_series(str(exc), series)) from None
        return selected, modality, reason, "auto"
    ids = _series_ids(series)
    if str(selection) not in ids:
        raise ValueError(f"Series {selection} is not in this upload; available series: {', '.join(ids)}.")
    chosen = series[ids.index(str(selection))]
    entry = _dicom_candidate(chosen, str(selection), None)
    if not entry["usable"]:
        raise ValueError(
            f"Series {selection} cannot be processed: {'; '.join(entry['problems']) or 'not a volume'}. "
            "Choose another series."
        )
    return chosen, entry["modality"], f"series {chosen.number} chosen by the user on the upload page.", "user"


def _volume_candidate(path: Path, root: Path) -> dict:
    rel = path.relative_to(root).as_posix() if root in path.parents else path.name
    entry: dict = {"id": rel, "name": rel, "usable": False, "problems": []}
    pixel_bytes = 0
    try:
        _validate_sidecars(path, root)
        reader = _volume_header(path)
        size = tuple(int(v) for v in reader.GetSize())
        pixel_bytes = _pixel_bytes(reader.GetPixelID())
        entry.update({
            "dimensions_xyz": list(size),
            "spacing_mm_xyz": [float(v) for v in reader.GetSpacing()],
            "pixel_type": sitk.GetPixelIDValueAsString(reader.GetPixelID()),
            "voxel_count": math.prod(size),
        })
        _check_volume_size(size, rel, pixel_bytes)
        entry["usable"] = True
    except ValueError as exc:
        entry["problems"].append(str(exc))
    entry["looks_like_mask"] = bool(_MASK_NAME.search(path.name)) or pixel_bytes == 1
    return entry


def _default_volume(entries: List[dict]) -> Tuple[dict | None, str | None]:
    usable = [e for e in entries if e["usable"]]
    if not usable:
        return None, None
    best = max(usable, key=lambda e: (not e["looks_like_mask"], e.get("voxel_count", 0)))
    reason = (f"'{best['name']}' chosen among {len(usable)} volumes: names or pixel types that look like masks or "
              "labels (mask, seg, label, 8-bit) are skipped first, then the volume with the most voxels.")
    return best, reason


def _volume_entries(extracted: List[Path], root: Path) -> List[dict]:
    return [_volume_candidate(p, root) for p in sorted(_volume_candidates(extracted))]


def list_candidates(upload: Path, job_dir: Path, max_expanded_bytes: int) -> dict:
    """What intake could load from an upload, and what it would pick (headers only; no pixels are decoded).

    ``kind`` is ``dicom`` (series in a ZIP), ``volumes`` (volume files in a ZIP) or ``volume`` (a single
    volume file). ``selectable`` is true when more than one candidate is usable, i.e. the user has a choice.
    ``error`` explains why nothing can be loaded automatically, when that is the case.
    """
    suffix = upload_suffix(upload.name)
    if suffix is None:
        raise ValueError("Unsupported upload format. Provide a CT series ZIP or a supported 3D medical image volume.")
    if suffix != ".zip":
        entry = _volume_candidate(upload, job_dir)
        entry.update(id=None, name=f"uploaded {suffix} volume", default=entry["usable"])
        return {"version": 1, "kind": "volume", "selectable": False, "default": None,
                "default_reason": None, "error": None if entry["usable"] else "; ".join(entry["problems"]),
                "candidates": [entry]}
    extracted, root = prepare_package(upload, job_dir, max_expanded_bytes)
    key = str(root.resolve())
    try:
        series = _scan(root)
        if series:
            ids = _series_ids(series)
            default = error = reason = None
            try:
                default, _, reason, _ = _resolve_dicom(series, None)
            except ValueError as exc:
                error = str(exc)
            candidates = [_dicom_candidate(s, i, default) for s, i in zip(series, ids)]
            default_id = next((c["id"] for c in candidates if c["default"]), None)
            return {"version": 1, "kind": "dicom", "selectable": sum(c["usable"] for c in candidates) > 1,
                    "default": default_id, "default_reason": reason, "error": error, "candidates": candidates}
        entries = _volume_entries(extracted, root)
        if not entries:
            return {"version": 1, "kind": "volumes", "selectable": False, "default": None, "default_reason": None,
                    "error": _NOTHING_FOUND, "candidates": []}
        best, reason = _default_volume(entries)
        for e in entries:
            e["default"] = e is best
        return {"version": 1, "kind": "volumes", "selectable": sum(e["usable"] for e in entries) > 1,
                "default": best["id"] if best else None, "default_reason": reason,
                "error": None if best else "No usable volume: " + " | ".join(
                    f"{e['name']}: {'; '.join(e['problems'])}" for e in entries),
                "candidates": entries}
    finally:
        _SCAN_CACHE.pop(key, None)


_NOTHING_FOUND = (
    "The ZIP contains no DICOM images and no 3D volume file (.nii, .nii.gz, .nrrd, .nhdr, .mha, .mhd, .hdr). "
    "Upload a ZIP of the CT series folder, or the volume file itself."
)

# ---------------------------------------------------------------------------
# Adapter registry – extensible matcher/handler pairs
# ---------------------------------------------------------------------------

_ADAPTER_REGISTRY: Dict[str, Dict[str, Callable]] = {}


def register_adapter(
    name: str,
    matcher: Callable[[Path, List[Path], Path], bool],
    handler: Callable[..., dict],
) -> None:
    """Register a new intake adapter.

    ``matcher`` receives the original upload path, the list of extracted paths (empty for non‑ZIP),
    and the package root directory. It returns ``True`` when the adapter can handle the upload.
    ``handler`` receives the same arguments plus ``job_dir``, ``output`` and ``max_expanded_bytes``,
    and the keyword ``selection`` (the user's candidate id from :func:`list_candidates`, or ``None`` for
    the automatic choice). It must return the metadata dict.
    """
    _ADAPTER_REGISTRY[name] = {"matcher": matcher, "handler": handler}


def _write_canonical(image: sitk.Image, output: Path, info: dict) -> dict:
    """Write the canonical NIfTI from the decoded image and record its geometry from the written header.

    The header is read back without pixels, so intake never holds a second full-volume copy.
    The HU check (ANN-61) measures the in-memory image here (zero-copy view, strided subsample) so it never has
    to read the volume back; ``hu_check.apply`` uses this result and rewrites the file only to correct an offset.
    """
    from emgmirror.ctapp import hu_check

    info["_hu_precheck"] = hu_check.check(image, dicom=info.get("adapter") == "dicom-series")
    sitk.WriteImage(image, str(output), True)
    reader = sitk.ImageFileReader()
    reader.SetFileName(str(output))
    reader.ReadImageInformation()
    info.update({
        "canonical_format": "NIfTI-1 single-file gzip",
        "canonical_volume": output.name,
        "canonical_pixel_type": sitk.GetPixelIDValueAsString(reader.GetPixelID()),
        "canonical_dimensions_xyz": tuple(int(v) for v in reader.GetSize()),
        "canonical_spacing_mm_xyz": tuple(float(v) for v in reader.GetSpacing()),
        "canonical_origin_mm": tuple(float(v) for v in reader.GetOrigin()),
        "canonical_direction": tuple(float(v) for v in reader.GetDirection()),
        "conversion_history": [{"operation": "container decode and NIfTI serialization", "resampled": False}],
        "source_package_retained": True,
    })
    return info

# ---------------------------------------------------------------------------
# Concrete adapters used in Phase 1
# ---------------------------------------------------------------------------

def _matcher_simpleitk_volume(upload: Path, extracted: List[Path], package_root: Path) -> bool:
    # Direct volume files, or volume files inside a ZIP (no DICOM series); several are chosen between.
    suffix = upload_suffix(upload.name)
    if suffix is None:
        return False
    if suffix == ".zip":
        if _scan(package_root):
            return False
        return len(_volume_candidates(extracted)) >= 1
    return suffix in DIRECT_SUFFIXES or suffix in (".nhdr", ".mhd", ".hdr")


def _handler_simpleitk_volume(
    upload: Path,
    extracted: List[Path],
    package_root: Path,
    job_dir: Path,
    output: Path,
    max_expanded_bytes: int,
    *,
    selection: str | None = None,
) -> dict:
    """Process a single volume (direct file, or the chosen one of the volumes extracted from a ZIP)."""
    choice: dict = {}
    if upload.suffix.lower() == ".zip":
        pkg_root = package_root
        entries = _volume_entries(extracted, package_root)
        if selection is not None:
            entry = next((e for e in entries if e["id"] == str(selection)), None)
            if entry is None:
                raise ValueError(f"'{selection}' is not a volume in this upload; available: "
                                 f"{', '.join(e['id'] for e in entries)}.")
            if not entry["usable"]:
                raise ValueError(f"'{selection}' cannot be processed: {'; '.join(entry['problems'])}. "
                                 "Choose another volume.")
            reason = f"'{entry['name']}' chosen by the user on the upload page."
        elif len(entries) == 1:
            entry, reason = entries[0], None
        else:
            entry, reason = _default_volume(entries)
            if entry is None:
                raise ValueError("None of the volumes in the ZIP can be processed: " + " | ".join(
                    f"{e['name']}: {'; '.join(e['problems'])}" for e in entries))
        source = package_root.joinpath(*PurePosixPath(entry["id"]).parts)
        if len(entries) > 1:
            choice = {
                "selected_candidate": entry["id"],
                "selection_reason": reason,
                "available_volumes": [
                    {"id": e["id"], "usable": e["usable"], "selected": e is entry} for e in entries
                ],
            }
    else:
        if selection is not None:
            raise ValueError("A series or volume choice applies only to ZIP uploads with several candidates.")
        source = upload
        pkg_root = job_dir
    _validate_sidecars(source, pkg_root)
    image, info = _read_volume(source)
    if upload.suffix.lower() == ".zip":
        info["package_format"] = "ZIP"
    info.update(choice)
    return _write_canonical(image, output, info)


def _matcher_dicom_series(upload: Path, extracted: List[Path], package_root: Path) -> bool:
    if upload.suffix.lower() != ".zip":
        return False
    return bool(_scan(package_root))


def _handler_dicom_series(
    upload: Path,
    extracted: List[Path],
    package_root: Path,
    job_dir: Path,
    output: Path,
    max_expanded_bytes: int,
    *,
    selection: str | None = None,
) -> dict:
    """Process a ZIP containing a DICOM series (the auto-selected one, or the user's choice)."""
    from emgmirror.ct import dicom

    dicom_series = _scan(package_root)
    selected, modality, reason, how = _resolve_dicom(dicom_series, selection)
    loaded = _loaded_slices(selected)
    resource_estimate = _check_volume_size(
        (int(selected.cols), int(selected.rows), loaded), "The selected DICOM series", copies=DICOM_INTAKE_COPIES
    )
    image = dicom.load_series(selected)
    ids = _series_ids(dicom_series)
    alternatives = [
        {"id": i, "series_number": int(s.number), "modality": s.modality, "slices": int(s.n_slices),
         "selected": s is selected}
        for s, i in zip(dicom_series, ids)
    ]
    warnings = []
    if len(selected.stacks) > 1:
        warnings.append(
            f"Series {selected.number} has gaps in its slice positions (missing slices): only the longest "
            f"contiguous part ({loaded} of {selected.n_slices} slices) was loaded. Export the complete series "
            "to process the whole scan."
        )
    info = {
        "adapter": "dicom-series",
        "source_format": "DICOM in ZIP",
        "selected_series_number": int(selected.number),
        "selected_candidate": ids[dicom_series.index(selected)],
        "modality": modality,
        "modality_source": "DICOM Modality tag of the selected series",
        "selection_reason": (
            "Selected by the existing primary‑series policy: finest volumetric CT voxel volume; "
            "ties prefer a sharp/bone kernel, then the series with the most slices."
        ) if how == "auto" and modality == "CT" else reason,
        "available_series": alternatives,
        "intensity_units": (
            "HU from DICOM rescale slope/intercept" if modality == "CT"
            else "MR signal intensity (arbitrary scanner units; not HU)"
        ),
        "dimensions_xyz": tuple(int(v) for v in image.GetSize()),
        "spacing_mm_xyz": tuple(float(v) for v in image.GetSpacing()),
        "origin_mm": tuple(float(v) for v in image.GetOrigin()),
        "direction": tuple(float(v) for v in image.GetDirection()),
        "coordinate_frame": "DICOM patient coordinates as read by SimpleITK",
        "resource_estimate": resource_estimate,
    }
    if warnings:
        info["warnings"] = warnings
    return _write_canonical(image, output, info)

# Register built‑in adapters
register_adapter("simpleitk-volume", _matcher_simpleitk_volume, _handler_simpleitk_volume)
register_adapter("dicom-series", _matcher_dicom_series, _handler_dicom_series)

# ---------------------------------------------------------------------------
# normalize_upload – core entry point
# ---------------------------------------------------------------------------

def normalize_upload(
    upload: Path,
    job_dir: Path,
    output: Path,
    max_expanded_bytes: int,
    modality_hint: str | None = None,
    selection: str | None = None,
) -> dict:
    """Resolve an upload and write a canonical NIfTI volume.

    The function extracts ZIP archives when needed (reusing an extraction made for the series listing),
    then iterates the registered adapters to find one whose ``matcher`` returns ``True``. The selected
    adapter's ``handler`` performs the conversion and returns the metadata dictionary.

    ``modality_hint`` applies to volume files (NIfTI/NRRD/MHA), which carry no modality; it
    defaults to CT. DICOM uploads use the Modality tag of the selected series instead.
    ``selection`` is a candidate id from :func:`list_candidates` (a DICOM series id or a volume path in
    the ZIP) chosen by the user; ``None`` uses the automatic choice. ``intake.json`` records which.
    """
    from emgmirror.ctapp import modality as modality_mod

    hint = modality_mod.normalize_modality(modality_hint, default=None)
    suffix = upload_suffix(upload.name)
    if suffix is None:
        raise ValueError(
            "Unsupported upload format. Provide a CT series ZIP or a supported 3D medical image volume."
        )
    selection = None if selection is None or str(selection).strip() == "" else str(selection).strip()

    extracted, package_root = prepare_package(upload, job_dir, max_expanded_bytes)
    key = str(package_root.resolve())
    try:
        for name, entry in _ADAPTER_REGISTRY.items():
            if entry["matcher"](upload, extracted, package_root):
                if name != "dicom-series" and hint in modality_mod.XRAY_MODALITIES:
                    raise ValueError(modality_mod.XRAY_MESSAGE)
                info = entry["handler"](upload, extracted, package_root, job_dir, output, max_expanded_bytes,
                                        selection=selection)
                break
        else:
            raise ValueError(_NOTHING_FOUND if suffix == ".zip" else
                             "No suitable intake adapter found for the uploaded data.")
    finally:
        _SCAN_CACHE.pop(key, None)
    info["selection"] = "user" if selection is not None else "auto"

    if "modality" in info:  # read from the data (DICOM); a hint does not override it
        if hint and hint != info["modality"]:
            info["modality_hint_ignored"] = hint
        modality = info["modality"]
    else:
        modality = hint or modality_mod.DEFAULT_MODALITY
        info["modality_source"] = "client hint" if hint else "default (no modality in volume files)"
    modality_mod.annotate_intake(info, modality, output)
    from emgmirror.ctapp import hu_check  # ANN-61: HU offset check (CT); refusal raises after recording
    hu_check.apply(info, output, job_dir)

    (job_dir / "intake.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    return info
