"""Phần tính số liệu của measure_aws/load_test.py: phân vị và concurrency từ dòng REPORT."""
from __future__ import annotations

import importlib.util

from geolife.paths import ROOT

_spec = importlib.util.spec_from_file_location("load_test", ROOT / "measure_aws" / "load_test.py")
load_test = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(load_test)


def test_percentile_interpolates_between_ranks():
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert load_test.pct(values, 50) == 3.0
    assert load_test.pct(values, 95) == 4.8
    assert load_test.pct([], 50) is None


def test_max_overlap_counts_concurrent_intervals():
    # [0,2] và [1,3] chồng nhau; [3,4] bắt đầu đúng lúc [1,3] kết thúc nên không tính là chồng
    assert load_test.max_overlap([(0, 2), (1, 3), (3, 4)]) == 2
    assert load_test.max_overlap([]) == 0


def test_lambda_stats_includes_init_in_the_busy_interval():
    reps = [
        {"end": 10.0, "stream": "a", "durationMs": 1000, "initMs": 8000, "maxMemoryMB": 700},   # bận từ 1 tới 10
        {"end": 5.0, "stream": "b", "durationMs": 500, "initMs": None, "maxMemoryMB": 650},     # bận từ 4,5 tới 5
    ]
    stats = load_test.lambda_stats(reps)
    assert stats["concurrency"] == 2
    assert stats["cold"] == 1
    assert stats["environments"] == 2
    assert stats["max_memory_mb"] == 700
