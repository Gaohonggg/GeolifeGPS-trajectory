"""Dữ liệu v_2 cho thử nghiệm drift: user gốc giữ nguyên, user mô phỏng đúng phép biến đổi, dựng lại không ghi gì."""
from __future__ import annotations

import json

import numpy as np
import pyarrow.parquet as pq
import pytest

from geolife.geo import haversine
from geolife_api.app.points import S3PointStore
from geolife_ops import drift_scenarios as ds
from geolife_ops.export_points import ExportError, build, upload, user_file

from .test_export_points import write_source
from ..test_publish import FakeS3


@pytest.fixture
def v1(tmp_path):
    src = write_source(tmp_path / "preprocess" / "v_1", users=(5, 7), n=2000)
    out = tmp_path / "serving" / "v_1"
    build(src, out, 1)
    return out


@pytest.fixture
def v2(v1, tmp_path):
    out = tmp_path / "serving" / "v_2"
    ds.build(v1, out)
    return out


def table(d, user):
    return pq.read_table(d / user_file(user))


def test_original_users_are_byte_copies(v1, v2):
    m1, m2 = (json.loads((d / "manifest.json").read_text()) for d in (v1, v2))
    by_user = {u["user"]: u for u in m2["users"]}
    assert all(by_user[u["user"]] == u for u in m1["users"])
    assert (v2 / user_file(5)).read_bytes() == (v1 / user_file(5)).read_bytes()
    assert sorted(by_user) == [5, 7, 10005, 10007, 20005, 20007]
    assert m2["data_version"] == 2 and m2["derived"]["scenarios"] == ds.SCENARIOS


def test_sensor_keeps_half_and_adds_noise(v1, v2):
    src, out = table(v1, 5).to_pandas(), table(v2, 10005).to_pandas()
    assert (out.user == 10005).all() and out.ts_utc.is_monotonic_increasing
    assert 0.45 < len(out) / len(src) < 0.55
    kept = src.set_index("ts_utc").loc[out.ts_utc]          # timestamp không đổi, chỉ bớt điểm
    d = haversine(kept.lat.to_numpy(), kept.lon.to_numpy(), out.lat.to_numpy(), out.lon.to_numpy())
    # khoảng cách tới điểm gốc của nhiễu 2 chiều σ = 50 m: trung bình bình phương 2σ²
    assert np.sqrt(np.mean(d ** 2)) == pytest.approx(50 * np.sqrt(2), rel=0.1)


def test_shift_moves_time_only(v1, v2):
    src, out = table(v1, 7).to_pandas(), table(v2, 20007).to_pandas()
    assert (out.ts_utc - src.ts_utc == np.timedelta64(12, "h")).all()
    assert (out.ts_local - src.ts_local == np.timedelta64(12, "h")).all()
    assert (out[["lat", "lon", "tz"]] == src[["lat", "lon", "tz"]]).all().all()


def test_rebuild_writes_nothing(v1, v2):
    mtime = (v2 / user_file(10005)).stat().st_mtime_ns
    status, _ = ds.build(v1, v2)
    assert status == "already_built" and (v2 / user_file(10005)).stat().st_mtime_ns == mtime


def test_rebuild_with_other_params_fails(v1, v2, monkeypatch):
    monkeypatch.setitem(ds.SCENARIOS, "shift", {"user_offset": 20000, "hours": 6})
    with pytest.raises(ExportError):
        ds.build(v1, v2)


def test_upload_and_read_like_v1(v2):
    s3 = FakeS3()
    status, m = upload(s3, "bucket", v2)
    assert status == "uploaded" and "data/serving/v_2/manifest.json" in s3.objects
    store = S3PointStore(str(v2))
    assert store.user_exists(20005) and len(store.fetch_points(20005)) == 2000
