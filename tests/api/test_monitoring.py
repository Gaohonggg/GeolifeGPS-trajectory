"""Dòng log dự đoán: đủ trường cho drift, và là một document EMF hợp lệ sau khi qua formatter JSON của Lambda."""
from __future__ import annotations

import json
import logging

import numpy as np
import pytest
from awslambdaric.lambda_runtime_log_utils import JsonFormatter

from geolife_api.monitoring import prediction_log as monitoring
from geolife_api.lambda_handlers import make_handler, make_worker_handler
from geolife_api.app.main import State, create_app
from geolife_api.app.model import synthetic_points
from geolife_api.monitoring.prediction_log import Monitor, input_summary, registry_version

from .test_jobs import RESULT, api, aws, drain, worker  # noqa: F401  (aws là fixture)
from .test_lambda_handler import call
from .test_routes import PLACE, FakeModel, FakeStore, points


class Context:
    aws_request_id = "req-1"
    function_name = "geolife-api"
    function_version = "10"


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.INFO, logger="geolife_api.monitoring.prediction_log")

    def get():
        return [r for r in caplog.records if getattr(r, "event", None) == "prediction"]

    return get


def as_lambda_json(record: logging.LogRecord) -> dict:
    """Dòng log như CloudWatch nhận khi function đặt log_format = JSON."""
    return json.loads(JsonFormatter().format(record))


@pytest.mark.parametrize(("uri", "version"), [
    ("s3://bucket/models/geolife_home_office/v=3/model", "3"),
    ("s3://bucket/models/geolife_home_office/v=12", "12"),
    ("models:/main.geolife.home_office/4", "4"),
    ("/tmp/model", None),
])
def test_registry_version(uri, version):
    assert registry_version(uri) == version


def test_input_summary():
    s = input_summary(synthetic_points(days=4))   # mỗi phút một điểm, local = UTC+8, nhà và chỗ làm cách ~2 km
    assert s["nPoints"] == 4 * 24 * 60
    assert s["nDays"] == 5                         # 4 ngày UTC lệch 8 giờ phủ 5 ngày local
    assert s["medianDtS"] == 60
    assert s["nightFrac"] == pytest.approx(8 / 24, abs=1e-4)
    assert 0.5 < s["rogKm"] < 1.5


def test_input_summary_single_point():
    s = input_summary(points(n=1))
    assert s["nPoints"] == 1 and s["medianDtS"] is None and s["rogKm"] == 0


def test_rog_matches_eda_definition():
    rng = np.random.default_rng(0)
    df = synthetic_points(days=2).assign(lat=lambda d: d.lat + rng.normal(0, 0.01, len(d)),
                                         lon=lambda d: d.lon + rng.normal(0, 0.01, len(d)))
    # EDA mục 9: căn bậc hai của trung bình bình phương khoảng cách tới trung vị toạ độ
    from geolife.geo import haversine
    d = haversine(df.lat, df.lon, np.median(df.lat), np.median(df.lon))
    assert input_summary(df)["rogKm"] == pytest.approx(np.sqrt(np.mean(d ** 2)) / 1000, abs=1e-3)


def sync_handler(store=None):
    model = FakeModel({"home": PLACE, "office": {"abstain_reason": "insufficient_workdays"}})
    state = State(store or FakeStore({5: points()}), model,
                  monitor=Monitor("api", "s3://b/models/geolife_home_office/v=3/model"))
    return make_handler(create_app(state=state))


def test_sync_prediction_writes_one_emf_line(records):
    h = sync_handler()
    h(*_event("/v1/users/5/predictions"))
    [rec] = records()
    line = as_lambda_json(rec)

    assert line["event"] == "prediction" and line["source"] == "sync" and line["userId"] == 5
    assert line["Function"] == "api" and line["ModelVersion"] == "3" and line["lambdaVersion"] == "10"
    assert line["algorithm"] == "stay_point" and line["algorithmVersion"] == 1
    assert line["inputNPoints"] == 3 and line["inputNDays"] == 1
    # formatter của Lambda bỏ trường None
    assert "homeAbstainReason" not in line and line["officeAbstainReason"] == "insufficient_workdays"
    assert line["HomeAbstain"] == 0 and line["OfficeAbstain"] == 1
    assert line["HomeConfidence"] == PLACE["confidence"] and "OfficeConfidence" not in line
    assert line["ColdStart"] == 1
    assert line["RequestMs"] >= line["S3ReadMs"] >= 0

    # EMF: mỗi metric khai báo có giá trị số ở cấp ngoài cùng, mỗi dimension có giá trị chuỗi
    [directive] = line["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "Geolife"
    assert isinstance(line["_aws"]["Timestamp"], int)
    for dims in directive["Dimensions"]:
        assert all(isinstance(line[d], str) for d in dims)
    names = {m["Name"] for m in directive["Metrics"]}
    assert {"RequestMs", "S3ReadMs", "InferenceMs", "NPoints", "ColdStart", "HomeConfidence"} <= names
    assert "OfficeConfidence" not in names
    assert all(isinstance(line[n], int | float) and not isinstance(line[n], bool) for n in names)


def test_cold_start_only_on_first_invocation(records):
    h = sync_handler()
    for _ in range(3):
        h(*_event("/v1/users/5/predictions"))
    assert [r.ColdStart for r in records()] == [1, 0, 0]


@pytest.mark.parametrize("path", ["/v1/users/9/predictions", "/v1/users/5/predictions?start=bad", "/v1/health"])
def test_no_prediction_line_without_prediction(records, path):
    sync_handler()(*_event(path))
    assert records() == []


def test_job_prediction_line(aws, records):  # noqa: F811
    with api(aws) as c:
        c.post("/v1/users/5/prediction-jobs")
    w = worker(aws)
    w.monitor = Monitor("worker", "s3://b/models/geolife_home_office/v=1/model")
    h = make_worker_handler(w)
    event = aws.receive()
    aws.ack(event, h(event, Context()))
    [rec] = records()
    line = as_lambda_json(rec)
    assert line["source"] == "job" and line["Function"] == "worker" and line["ModelVersion"] == "1"
    assert line["ColdStart"] == 1 and line["lambdaVersion"] == "10"


def test_local_run_without_monitor_writes_nothing(records):
    model = FakeModel(RESULT)
    h = make_handler(create_app(state=State(FakeStore({5: points()}), model)))
    status, _, _ = call(h, "POST", "/v1/users/5/predictions")
    assert status == 200 and records() == []


def _event(path_query: str) -> tuple[dict, Context]:
    from .test_lambda_handler import http_api_event
    path, _, query = path_query.partition("?")
    method = "GET" if path.endswith("health") else "POST"
    return http_api_event(method, path, query), Context()


def test_invocation_context_is_per_call():
    monitoring.invocation.set({"lambdaVersion": "7", "coldStart": True})
    h = sync_handler()
    h(*_event("/v1/health"))
    assert monitoring.invocation.get() == {"lambdaVersion": "10", "coldStart": True}
