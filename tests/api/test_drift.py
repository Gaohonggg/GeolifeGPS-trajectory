"""PSI, baseline và job drift: đọc dòng log dự đoán, so với baseline của đúng model version, phát metric qua EMF."""
from __future__ import annotations

import io
import json
import logging

import numpy as np
import pytest
from botocore.exceptions import ClientError

from geolife_api.monitoring import drift

from .test_monitoring import as_lambda_json

URI = "s3://bucket/monitoring/baseline"


def rows(n, seed=0, dt_scale=1.0, version="1", abstain_p=0.4):
    """Dòng log dự đoán giả: input theo phân bố cố định, `dt_scale` kéo giãn khoảng lấy mẫu."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        abstain = int(rng.random() < abstain_p)
        r = {"event": "prediction", "ModelVersion": version,
             "inputNPoints": int(rng.lognormal(9, 1)), "inputNDays": int(rng.integers(1, 15)),
             "inputMedianDtS": float(rng.lognormal(0.7, 0.4) * dt_scale), "inputNightFrac": float(rng.beta(2, 5)),
             "inputRogKm": float(rng.lognormal(2, 0.5)), "HomeAbstain": 0, "OfficeAbstain": abstain}
        r["HomeConfidence"] = float(rng.beta(5, 3))
        if not abstain:
            r["OfficeConfidence"] = float(rng.beta(4, 4))
        out.append(r)
    return out


def test_psi_zero_for_same_counts_and_grows_with_shift():
    base = [100] * 10
    assert drift.psi(base, base) == 0
    assert drift.psi(base, [10] * 5 + [190] * 5) > drift.psi(base, [80] * 5 + [120] * 5) > 0


def test_empty_bin_on_one_side_gives_finite_psi():
    assert np.isfinite(drift.psi([500, 0], [0, 500])) and drift.psi([500, 0], [0, 500]) > 2


def test_bins_from_quantiles_drop_duplicate_edges():
    v = np.array([1, 1, 1, 1, 1, 2, 2, 3, 3, 14], dtype=float)
    edges = drift.bin_edges("inputNDays", v)
    assert edges == sorted(set(edges)) and len(edges) < drift.BINS - 1
    assert drift.histogram(v, edges).sum() == len(v)
    assert drift.bin_edges("OfficeAbstain", v) == [0.5]


def test_histogram_bins_are_left_closed():
    assert drift.histogram(np.array([0.0, 0.5, 1.0, 2.0]), [0.5, 1.0]).tolist() == [1, 1, 2]


def test_min_samples_keeps_expected_noise_under_limit():
    need = drift.min_samples(10, 700)
    assert (10 - 1) * (1 / 700 + 1 / need) <= drift.NOISE_PSI < (10 - 1) * (1 / 700 + 1 / (need - 1))
    assert drift.min_samples(10, 150) is None            # baseline quá ít mẫu cho 10 bin
    assert drift.min_samples(2, 700) < 30


def test_same_distribution_stays_under_threshold():
    base = drift.build_baseline(rows(700), "1", {})
    result = drift.evaluate("1", base, rows(400, seed=1))
    assert result["status"] == "ok" and result["DriftPSI"] < 0.1
    # chỉ ~60% dự đoán có confidence của office: ~240 giá trị, dưới số mẫu tối thiểu
    assert set(result["skipped"]) == {"OfficeConfidence"}


def test_sparser_sampling_crosses_threshold():
    base = drift.build_baseline(rows(700), "1", {})
    result = drift.evaluate("1", base, rows(600, seed=1, dt_scale=2))
    assert result["psi"]["inputMedianDtS"] > 0.2 and result["psi"]["inputNPoints"] < 0.1


def test_too_few_predictions_give_no_metric():
    base = drift.build_baseline(rows(700), "1", {})
    result = drift.evaluate("1", base, rows(20, seed=1))
    assert result["status"] == "insufficient_samples" and "DriftPSI" not in result
    assert result["skipped"]["inputMedianDtS"]["need"] > 20


def test_no_baseline():
    assert drift.evaluate("4", None, rows(10)) == {"ModelVersion": "4", "status": "no_baseline", "n": 10}


@pytest.fixture
def drift_records(caplog):
    caplog.set_level(logging.INFO, logger="geolife_api.monitoring.drift")
    return lambda: [r for r in caplog.records if getattr(r, "event", None) == "drift"]


def test_record_is_valid_emf_with_and_without_dimension(drift_records):
    base = drift.build_baseline(rows(700), "1", {})
    drift.record(drift.evaluate("1", base, rows(600, seed=1)), 0, 1_800_000)
    line = as_lambda_json(drift_records()[0])
    directive = line["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "Geolife" and directive["Dimensions"] == [["ModelVersion"], []]
    assert line["ModelVersion"] == "1" and line["DriftPSI"] == max(line["psi"].values())
    assert line["windowStart"] == "1970-01-01T00:00:00Z" and line["windowEnd"] == "1970-01-01T00:30:00Z"


def test_record_without_metric_when_skipped(drift_records):
    drift.record(drift.evaluate("4", None, rows(3)), 0, 1)
    assert "_aws" not in as_lambda_json(drift_records()[0])


class FakeLogs:
    """FilterLogEvents qua paginator, theo log group và khoảng [startTime, endTime] (hai đầu đều tính)."""

    def __init__(self, events: dict[str, list[tuple[int, dict]]]):
        self.events = events
        self.calls = []

    def get_paginator(self, name):
        assert name == "filter_log_events"
        return self

    def paginate(self, logGroupName, startTime, endTime, filterPattern):
        self.calls.append((logGroupName, startTime, endTime))
        found = [{"timestamp": t, "message": json.dumps(m)} for t, m in self.events.get(logGroupName, [])
                 if startTime <= t <= endTime and m.get("event") == "prediction"]
        yield {"events": found}


class FakeS3:
    def __init__(self, objects=None):
        self.objects = objects or {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, **_):
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body


def test_baseline_written_once():
    s3 = FakeS3()
    base = drift.build_baseline(rows(50), "1", {})
    assert drift.write_baseline(s3, URI, base)
    assert "monitoring/baseline/model_v=1/baseline.json" in s3.objects
    assert not drift.write_baseline(s3, URI, base)
    assert drift.read_baseline(s3, URI, "1")["n"] == 50 and drift.read_baseline(s3, URI, "3") is None


def test_job_reads_recent_window_per_version(drift_records):
    now = 10_000_000
    s3 = FakeS3()
    drift.write_baseline(s3, URI, drift.build_baseline(rows(700), "1", {}))
    recent = [(now - 120_000, r) for r in rows(400, seed=1, dt_scale=2) + rows(5, version="3")]
    logs = FakeLogs({"api": recent + [(now - 3_600_000, r) for r in rows(400, seed=2)],   # ngoài cửa sổ
                     "worker": [(now - 30_000, r) for r in rows(5, seed=3)]})          # chưa qua lag
    job = drift.Job(logs, s3, ["api", "worker"], URI, window_s=1800, lag_s=60)
    out = job.run({}, now)
    assert logs.calls == [("api", now - 1_860_000, now - 60_001), ("worker", now - 1_860_000, now - 60_001)]
    v1, v3 = out["versions"]
    assert v1["ModelVersion"] == "1" and v1["n"] == 400 and v1["DriftPSI"] > 0.2
    assert v3 == {"ModelVersion": "3", "status": "no_baseline", "n": 5}
    assert [r.ModelVersion for r in drift_records()] == ["1", "3"]


def test_job_uses_range_from_event():
    logs = FakeLogs({})
    job = drift.Job(logs, FakeS3(), ["api"], URI, window_s=1800, lag_s=60)
    out = job.run({"start": "2026-12-01T03:00:00Z", "end": "2026-12-01T03:10:00+00:00"}, 0)
    assert out == {"windowStart": "2026-12-01T03:00:00Z", "windowEnd": "2026-12-01T03:10:00Z", "versions": []}
