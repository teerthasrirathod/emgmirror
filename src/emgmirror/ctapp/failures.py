"""Failure classes for upload jobs (ANN-29).

Every failed job reports a plain message, a stable ``error_class`` and, where useful, a suggested
``action``. Only ``input_refused`` says something about the uploaded scan; every other class is about
the server, so the message never blames the scan.

``error_class`` contract (stored in ``status.json`` with ``error``, ``action`` and ``retryable``):

* ``input_refused``     - the engine or intake refused this input (its own text is kept).
* ``out_of_memory``     - the worker ran out of memory (MemoryError, killed by a signal, CUDA/host OOM).
* ``timeout``           - a processing step ran past its time limit.
* ``model_unavailable`` - a model, its weights or a runtime package is missing on this server.
* ``internal``          - anything else.

The classifiers read only the engine's log tail and the exception type. The engine input is a
de-identified NIfTI, so the log carries no DICOM metadata; messages shown to users carry the job id only.
"""
from __future__ import annotations

import re
import subprocess
import zipfile

INPUT_REFUSED = "input_refused"
OUT_OF_MEMORY = "out_of_memory"
TIMEOUT = "timeout"
MODEL_UNAVAILABLE = "model_unavailable"
INTERNAL = "internal"
CLASSES = (INPUT_REFUSED, OUT_OF_MEMORY, TIMEOUT, MODEL_UNAVAILABLE, INTERNAL)

ACTION_DIFFERENT_SERIES = "Upload a different series."
ACTION_RETRY_OR_SMALLER = "Retry later, or upload a smaller series."
ACTION_RETRY_LATER = "Retry later."

# A process killed by SIGKILL: -9 from subprocess, 137 (128 + 9) when a shell or container reports it.
KILLED_RETURNCODES = frozenset({-9, 137})
_OOM = re.compile(r"MemoryError|CUDA out of memory|Cannot allocate memory|OutOfMemoryError|std::bad_alloc", re.I)
_MODEL = re.compile(
    r"ModuleNotFoundError|No module named|ImportError|"
    r"operator \S+ does not exist|"  # torch / torchvision version mismatch at import time
    r"(weights?|checkpoint|model files?|\.pth|\.pt\b|nnU-?Net).*(not found|missing|No such file)|"
    r"(not found|missing|No such file).*(weights?|checkpoint|model files?|\.pth|\.pt\b|nnU-?Net)",
    re.I,
)


class JobFailure(Exception):
    """A classified job failure; ``str()`` is the user-facing message."""

    def __init__(self, error_class: str, message: str, action: str | None = None):
        assert error_class in CLASSES, error_class
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.action = action

    @property
    def retryable(self) -> bool:
        # the same input would be refused again; every other class is about the server
        return self.error_class != INPUT_REFUSED

    def status(self) -> dict:
        return {"error": self.message[:400], "error_class": self.error_class, "action": self.action,
                "retryable": self.retryable}


def refused(message: str) -> JobFailure:
    return JobFailure(INPUT_REFUSED, message, ACTION_DIFFERENT_SERIES)


def out_of_memory() -> JobFailure:
    return JobFailure(OUT_OF_MEMORY, "The scan is too large for the current processing worker.", ACTION_RETRY_OR_SMALLER)


def timeout() -> JobFailure:
    return JobFailure(TIMEOUT, "Processing took longer than the time limit on this server.", ACTION_RETRY_OR_SMALLER)


def model_unavailable(job: str) -> JobFailure:
    return JobFailure(
        MODEL_UNAVAILABLE,
        f"A processing component is unavailable on this server (reference {job}). This is not a problem with your scan.",
        ACTION_RETRY_LATER,
    )


def internal(job: str) -> JobFailure:
    return JobFailure(INTERNAL, f"Something went wrong on our side (reference {job}).", ACTION_RETRY_LATER)


def classify_process(returncode: int, log_tail: list[str], job: str) -> JobFailure:
    """Classify a failed subprocess from its return code and the last lines of its log."""
    # the engine's own refusal is the most specific answer (it prints "refused: <reason>" last)
    for line in reversed(log_tail[-3:]):
        if line.startswith("refused:"):
            return refused(line[len("refused:"):].strip() or "The scan was refused.")
    # "[ctseg] ..." progress lines report optional models that were skipped earlier in a run that then went
    # on; only the error output itself (traceback, last exception line) decides the class
    text = "\n".join(ln for ln in log_tail if not ln.startswith("[ctseg]"))
    if returncode in KILLED_RETURNCODES or _OOM.search(text):
        return out_of_memory()
    if _MODEL.search(text):
        return model_unavailable(job)
    return internal(job)


def classify_exception(exc: BaseException, job: str) -> JobFailure:
    """Classify an exception raised in the worker process itself."""
    if isinstance(exc, JobFailure):
        return exc
    if isinstance(exc, ValueError):  # intake: X-ray coming soon, unsupported file, unreadable volume, ...
        return refused(str(exc) or "The upload could not be read.")
    if isinstance(exc, zipfile.BadZipFile):
        return refused("The ZIP archive could not be read.")
    if isinstance(exc, MemoryError):
        return out_of_memory()
    if isinstance(exc, subprocess.TimeoutExpired):
        return timeout()
    if isinstance(exc, ImportError):  # includes ModuleNotFoundError
        return model_unavailable(job)
    return internal(job)


# ------------------------------------------------------------------ partial results
def partial_reasons(provenance: dict, labels: dict, analysis: dict | None) -> list[dict]:
    """Why a successful run is incomplete, from what ctseg and the analysis sidecar already report.

    A model run with status ``unavailable`` or ``failed`` (e.g. MOOSE peripheral bones) and an analysis
    sidecar with status ``not_scheduled`` each add one reason. Structures are the catalog anatomy whose
    scheduled model did not complete, as listed in ``labels.json`` ``qc.anatomy_coverage``.
    """
    coverage = labels.get("qc", {}).get("anatomy_coverage", []) or []
    reasons: list[dict] = []
    for run in provenance.get("models", []) or []:
        status = run.get("status")
        if status not in ("unavailable", "failed"):
            continue
        source = run.get("source", "")
        names = [item.get("name") or item.get("anatomy_id") for item in coverage
                 if item.get("status") in ("unavailable", "failed") and source in (item.get("scheduled_models") or [])]
        verb = "was unavailable" if status == "unavailable" else "failed"
        reasons.append({
            "code": f"model_{status}",
            "source": source,
            "structures": names,
            "message": f"Model {source} {verb}; its structures were not modelled.",
        })
    if analysis is not None and analysis.get("status") == "not_scheduled":
        reasons.append({"code": "analysis_not_scheduled", "message": "Finding analysis was not run for this job."})
    return reasons
