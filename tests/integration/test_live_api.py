"""Test trên API đang chạy: contract và kết quả end-to-end qua nguồn điểm + model.

    API_URL=<url của API> uv run pytest -m integration
"""
from __future__ import annotations

import os
import time

import httpx
import numpy as np
import pytest
import schemathesis
from schemathesis.specs.openapi.checks import ignored_auth, positive_data_acceptance, unsupported_method

from geolife.paths import ROOT

from ..conftest import expected_predictions

API_URL = os.environ.get("API_URL", "http://localhost:8000")
pytestmark = pytest.mark.integration


def _api_up() -> bool:
    try:
        return httpx.get(f"{API_URL}/v1/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


if not _api_up():
    pytest.skip(f"API không chạy ở {API_URL}", allow_module_level=True)

schema = schemathesis.openapi.from_path(ROOT / "docs" / "openapi.yaml")
schema.config.update(base_url=f"{API_URL}/v1")


@schema.parametrize()
def test_contract(case):
    response = case.call(timeout=120)
    if case.operation.definition.raw.get("operationId") == "getStoredPrediction" and response.status_code == 404 \
            and response.json() == {"detail": "Not Found"}:
        # endpoint đọc kết quả lưu sẵn chạy trên function geolife-reader (route riêng trên HTTP API); API chạy ở local
        # (make api) chỉ là function API nên không có route này
        pytest.skip("stored predictions are served by geolife-reader on AWS")
    # API không thực thi xác thực OAuth2 khai báo trong spec, nên bỏ check "API bỏ qua auth"
    excluded = [ignored_auth]
    if response.status_code == 400 and response.json() == {"message": "Bad Request"}:
        # API Gateway tự trả 400 cho path có percent-encoding không giải mã được (vd. jobId "%25"), không chuyển tới
        # app, nên body không theo contract
        return
    if response.status_code == 400 and response.json()["error"]["code"] == "invalid_time_range":
        # start >= end hợp lệ theo schema (OpenAPI không diễn tả được ràng buộc giữa hai tham số) nhưng spec yêu cầu 400
        excluded.append(positive_data_acceptance)
    content_type = response.headers.get("content-type", [""])[0]   # schemathesis: tên header → danh sách giá trị
    if case.method.upper() == "TRACE" and not content_type.startswith("application/json"):
        # API Gateway (HTTP API) tự trả 405 cho TRACE, không chuyển tới app, nên response thiếu header Allow
        excluded.append(unsupported_method)
    case.validate_response(response, excluded_checks=excluded)


def test_every_user_matches_batch_results():
    """Mọi user có trong results/: kết quả của API khớp predictions.csv của model version trả response đó.

    Khi đang canary, request của cùng một lần chạy rơi vào hai version, nên mỗi response so với kết quả của version
    ghi trong chính response.
    """
    first = httpx.post(f"{API_URL}/v1/users/5/predictions", timeout=120).json()
    wants = {}

    def want_for(model: dict):
        key = (model["name"], model["version"])
        if key not in wants:
            wants[key] = expected_predictions(*key).set_index(["user", "role"])
        return wants[key]

    users = sorted(want_for(first["model"]).index.get_level_values("user").unique())
    with httpx.Client(base_url=f"{API_URL}/v1", timeout=300) as c:
        for user in users:
            body = c.post(f"/users/{user}/predictions").json()
            want = want_for(body["model"])
            for role in ("home", "office"):
                got, exp = body[role], want.loc[(user, role)]
                if isinstance(exp.abstain_reason, str):
                    assert got == {"abstain_reason": exp.abstain_reason}, (user, role)
                else:
                    keys = ["lat", "lon", "hours", "days", "confidence", "regularity", "margin"]
                    np.testing.assert_allclose([got[k] for k in keys], exp[keys].to_numpy(float),
                                               rtol=1e-9, err_msg=f"user {user} {role}")


def test_job_matches_sync_response():
    """Job của user 5 chạy xong và ra đúng kết quả của endpoint sync trên cùng model version."""
    with httpx.Client(base_url=API_URL, timeout=120) as c:
        r = c.post("/v1/users/5/prediction-jobs")
        if r.status_code == 503 and r.json()["error"]["code"] == "jobs_unavailable":
            pytest.skip("API chưa cấu hình job (JOBS_TABLE / JOBS_QUEUE_URL)")
        assert r.status_code == 202
        deadline = time.monotonic() + 300
        while (job := c.get(r.headers["location"]).json())["status"] not in ("succeeded", "failed"):
            assert time.monotonic() < deadline, job
            time.sleep(1)
        assert job["status"] == "succeeded", job
        # Khi đang canary, request sync và job được chia model độc lập với nhau: gọi sync lại tới khi trùng model của job.
        for _ in range(30):
            sync = c.post("/v1/users/5/predictions").json()
            if sync["model"] == job["result"]["model"]:
                break
        else:
            pytest.fail(f"no sync response from {job['result']['model']}")
    assert job["result"] == sync


def test_stored_prediction_matches_last_sync_response():
    """Request sync không có start / end được lưu lại; endpoint đọc trả đúng kết quả đó từ bảng (`stored.hit`)."""
    with httpx.Client(base_url=API_URL, timeout=120) as c:
        sync = c.post("/v1/users/5/predictions").json()
        r = c.get("/v1/users/5/prediction")
        if r.status_code == 404 and r.json() == {"detail": "Not Found"}:
            pytest.skip("stored predictions are served by geolife-reader on AWS")
    assert r.status_code == 200, r.text
    body = r.json()
    meta = body.pop("stored")
    assert meta["hit"] is True and meta["model_version"] >= 1 and meta["data_version"]
    # Lần chạy tính sẵn có thể ghi đè ngay sau request sync; khi đó kết quả là của lần chạy đó.
    if meta["source"] == "sync":
        assert body == sync
