import os
import sys
import pytest

from scripts.pipeline_benchmark import StageTracker, monitor


def test_stage_tracker_accumulates_durations_and_peak_memory():
    tracker = StageTracker()
    tracker.apply({"action": "start", "stage": "segmentation", "time": 10.0})
    tracker.sample_rss(1024)
    tracker.apply({"action": "end", "stage": "segmentation", "time": 12.5})
    tracker.apply({"action": "start", "stage": "segmentation", "time": 13.0})
    tracker.sample_rss(2048)
    tracker.apply({"action": "end", "stage": "segmentation", "time": 14.0})

    assert tracker.metrics["segmentation"] == {"wall_time_s": 3.5, "peak_rss_bytes": 2048}


def test_monitor_records_child_stage_metrics(tmp_path):
    events = tmp_path / "events.jsonl"
    code = """
import json
import os
import time
from pathlib import Path

path = Path(os.environ["CTAPP_BENCHMARK_EVENTS"])
with path.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"action": "start", "stage": "segmentation", "time": time.perf_counter()}) + "\\n")
    f.flush()
    memory = bytearray(2_000_000)
    time.sleep(0.3)
    f.write(json.dumps({"action": "end", "stage": "segmentation", "time": time.perf_counter()}) + "\\n")
"""
    env = {**os.environ, "CTAPP_BENCHMARK_EVENTS": str(events)}

    code_out, elapsed, peak_rss, tracker = monitor(
        [sys.executable, "-c", code], env, events, timeout_s=5, sample_interval_s=0.02)

    assert code_out == 0
    assert elapsed >= 0.25
    assert peak_rss > 0
    assert tracker.metrics["segmentation"]["wall_time_s"] >= 0.25
    assert tracker.metrics["segmentation"]["peak_rss_bytes"] > 0


def test_missing_public_ct_is_reported_without_starting_pipeline(tmp_path):
    from scripts.pipeline_benchmark import run_subject

    with pytest.raises(FileNotFoundError, match="missing public CT input for s1152"):
        run_subject(tmp_path, "s1152", "cpu", "skeletal", 1)


def test_missing_public_dataset_metadata_is_reported(tmp_path):
    from scripts.pipeline_benchmark import run_subject

    (tmp_path / "s1152").mkdir()
    (tmp_path / "s1152" / "ct.nii.gz").write_bytes(b"public fixture placeholder")
    with pytest.raises(FileNotFoundError, match="missing TotalSegmentator public dataset metadata"):
        run_subject(tmp_path, "s1152", "cpu", "skeletal", 1)
