"""Hàm dùng chung cho các notebook đo trên AWS trong `measure_aws/`.

Notebook chạy từ gốc repo hoặc từ `measure_aws/`, với `AWS_PROFILE` / `AWS_REGION` như Makefile (mặc định
`geolife-dev`, `ap-southeast-1`). Mọi số đo lấy từ tài nguyên thật: HTTP API, log và metric của CloudWatch.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import boto3
import httpx
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "infra" / "app"
IMAGES = ROOT / "docs" / "infra" / "lambda" / "images"

os.environ.setdefault("AWS_PROFILE", "geolife-dev")
os.environ.setdefault("AWS_REGION", "ap-southeast-1")

LOG_GROUPS = {"api": "/aws/lambda/geolife-api", "worker": "/aws/lambda/geolife-worker",
              "reader": "/aws/lambda/geolife-reader", "dispatch": "/aws/lambda/geolife-precompute-dispatch",
              "access": "/aws/apigateway/geolife-api"}


def session() -> boto3.Session:
    return boto3.Session(region_name=os.environ["AWS_REGION"])


def tf_outputs() -> dict:
    """Output của stack app (URL, tên function, hàng đợi...)."""
    out = subprocess.run(["terraform", f"-chdir={APP_DIR}", "output", "-json"], check=True, capture_output=True,
                         text=True).stdout
    return {k: v["value"] for k, v in json.loads(out).items()}


def now_ms() -> int:
    return int(time.time() * 1000)


def ts(ms: float) -> str:
    """Giờ Việt Nam để đọc bảng; dữ liệu vẫn giữ epoch ms."""
    return pd.Timestamp(ms, unit="ms", tz="Asia/Ho_Chi_Minh").strftime("%H:%M:%S")


# ---- gọi API ----

def predict(url: str, user: int, start: str | None = None, end: str | None = None, timeout: float = 35) -> dict:
    """Một request sync; trả status, thời gian phía client, cold start, request id của API Gateway.

    Không nhận được response trong `timeout` giây (mất mạng, máy đo bị treo) thì status là "no_response", để một
    request hỏng không làm dừng cả lần replay.
    """
    params = {k: v for k, v in (("start", start), ("end", end)) if v}
    t = now_ms()
    t0 = time.perf_counter()
    try:
        r = httpx.post(f"{url}/v1/users/{user}/predictions", params=params, timeout=timeout)
    except httpx.TransportError:
        return {"user": user, "status": "no_response", "t": t, "clientMs": round((time.perf_counter() - t0) * 1000),
                "cold": False, "apigwRequestId": None}
    return {"user": user, "status": r.status_code, "t": t, "clientMs": round((time.perf_counter() - t0) * 1000),
            "cold": r.headers.get("x-cold-start") == "1", "apigwRequestId": r.headers.get("apigw-requestid")}


def stored(url: str, user: int, timeout: float = 35) -> dict:
    """Một lần gọi `GET /v1/users/{id}/prediction`; trả status, thời gian phía client, mã lỗi (`error.code`), kết quả
    lấy từ bảng hay vừa tính (`stored.hit`) và nguồn ghi, model của item (`stored.source`, `stored.model_version`)."""
    t = now_ms()
    t0 = time.perf_counter()
    r = httpx.get(f"{url}/v1/users/{user}/prediction", timeout=timeout)
    ms = round((time.perf_counter() - t0) * 1000)
    body = r.json()
    meta = body.get("stored", {}) if r.status_code == 200 else {}
    return {"user": user, "status": r.status_code, "t": t, "clientMs": ms,
            "code": None if r.status_code == 200 else body.get("error", {}).get("code"),
            "hit": meta.get("hit"), "source": meta.get("source"), "modelVersion": meta.get("model_version"),
            "apigwRequestId": r.headers.get("apigw-requestid")}


def invoke_predict(function: str, qualifier: str, user: int, start: str | None = None,
                   end: str | None = None) -> dict:
    """Một request sync gọi thẳng một Lambda version (không qua API Gateway và chia traffic của alias live).

    Event theo HTTP API payload v2, như API Gateway gửi; handler xử lý như request thật và ghi dòng log dự đoán.
    """
    path = f"/v1/users/{user}/predictions"
    query = "&".join(f"{k}={v}" for k, v in (("start", start), ("end", end)) if v)
    event = {"version": "2.0", "routeKey": "$default", "rawPath": path, "rawQueryString": query,
             "headers": {"host": "replay"}, "isBase64Encoded": False,
             "requestContext": {"http": {"method": "POST", "path": path, "protocol": "HTTP/1.1",
                                         "sourceIp": "127.0.0.1", "userAgent": "replay"},
                                "requestId": f"replay-{user}-{now_ms()}", "routeKey": "$default", "stage": "$default"}}
    t = now_ms()
    r = _lambda().invoke(FunctionName=function, Qualifier=qualifier, Payload=json.dumps(event).encode())
    body = json.loads(r["Payload"].read())
    return {"user": user, "status": body.get("statusCode"), "t": t, "clientMs": now_ms() - t,
            "lambdaVersion": r.get("ExecutedVersion")}


_clients: dict[str, object] = {}


def _lambda():
    # một client dùng chung cho các thread (client của boto3 an toàn khi dùng từ nhiều thread)
    if "lambda" not in _clients:
        from botocore.config import Config

        _clients["lambda"] = session().client("lambda", config=Config(read_timeout=60, max_pool_connections=32))
    return _clients["lambda"]


def replay(call, items: list[dict], workers: int = 8) -> pd.DataFrame:
    """Gọi `call(**item)` cho mọi item, `workers` lời gọi cùng lúc; trả bảng kết quả theo thứ tự của `items`."""
    with ThreadPoolExecutor(workers) as pool:
        return pd.DataFrame(list(pool.map(lambda it: call(**it), items)))


def submit_job(url: str, user: int) -> str:
    r = httpx.post(f"{url}/v1/users/{user}/prediction-jobs", timeout=30)
    r.raise_for_status()
    return r.json()["job_id"]


def wait_job(url: str, job_id: str, timeout_s: float = 600, poll_s: float = 1) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        job = httpx.get(f"{url}/v1/jobs/{job_id}", timeout=30).json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(poll_s)
    raise TimeoutError(job_id)


# ---- log ----

def insights(query: str, groups: list[str], start_ms: int, end_ms: int) -> pd.DataFrame:
    """Chạy một truy vấn Logs Insights, trả DataFrame (cột chuỗi như Logs Insights trả về)."""
    logs = session().client("logs")
    qid = logs.start_query(logGroupNames=groups, startTime=start_ms // 1000, endTime=end_ms // 1000 + 1,
                           queryString=query)["queryId"]
    while True:
        r = logs.get_query_results(queryId=qid)
        if r["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        time.sleep(1)
    if r["status"] != "Complete":
        raise RuntimeError(f"Logs Insights: {r['status']}")
    return pd.DataFrame([{f["field"]: f["value"] for f in row if f["field"] != "@ptr"} for row in r["results"]])


def log_events(group: str, start_ms: int, end_ms: int, pattern: str = "") -> list[dict]:
    """Mọi dòng log của một log group trong khoảng thời gian (FilterLogEvents), message đã parse JSON."""
    logs = session().client("logs")
    out = []
    for page in logs.get_paginator("filter_log_events").paginate(
            logGroupName=group, startTime=int(start_ms), endTime=int(end_ms), filterPattern=pattern):
        for e in page["events"]:
            try:
                msg = json.loads(e["message"])
            except ValueError:
                continue
            # eventMs: thời điểm của dòng log; ingestMs: lúc CloudWatch Logs nhận; bytes: cỡ dòng (tính tiền nạp log)
            out.append({**msg, "eventMs": e["timestamp"], "ingestMs": e.get("ingestionTime"),
                        "stream": e["logStreamName"], "bytes": len(e["message"].encode())})
    return out


def prediction_lines(start_ms: int, end_ms: int, functions=("api", "worker")) -> pd.DataFrame:
    """Dòng log `event = "prediction"` (`geolife_api.monitoring.prediction_log`) của các function trong khoảng
    thời gian."""
    rows = []
    for f in functions:
        rows += log_events(LOG_GROUPS[f], start_ms, end_ms, '{ $.event = "prediction" }')
    return pd.DataFrame(rows)


# ---- metric ----

def metric_series(namespace: str, name: str, dims: dict, stat: str, start_ms: int, end_ms: int,
                  period: int = 60) -> pd.Series:
    cw = session().client("cloudwatch")
    q = {"Id": "m", "MetricStat": {"Metric": {"Namespace": namespace, "MetricName": name,
                                              "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]},
                                   "Period": period, "Stat": stat}}
    r = cw.get_metric_data(MetricDataQueries=[q], StartTime=datetime.fromtimestamp(start_ms / 1000, UTC),
                           EndTime=datetime.fromtimestamp(end_ms / 1000, UTC))
    res = r["MetricDataResults"][0]
    return pd.Series(res["Values"], index=pd.to_datetime(res["Timestamps"])).sort_index()


def metric_expr(expression: str, start_ms: int, end_ms: int, period: int = 60) -> pd.Series:
    """Một biểu thức metric math (vd. SUM(SEARCH(...))) qua GetMetricData."""
    cw = session().client("cloudwatch")
    r = cw.get_metric_data(MetricDataQueries=[{"Id": "e", "Expression": expression, "Period": period}],
                           StartTime=datetime.fromtimestamp(start_ms / 1000, UTC),
                           EndTime=datetime.fromtimestamp(end_ms / 1000, UTC))
    res = r["MetricDataResults"][0]
    return pd.Series(res["Values"], index=pd.to_datetime(res["Timestamps"]), dtype=float).sort_index()


def widget_image(widget: dict, path: Path, width: int = 900, height: int = 400) -> Path:
    """Vẽ một widget metric bằng GetMetricWidgetImage (giống widget trên dashboard) và lưu PNG."""
    cw = session().client("cloudwatch")
    png = cw.get_metric_widget_image(MetricWidget=json.dumps({"width": width, "height": height, **widget}))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png["MetricWidgetImage"])
    return path


# ---- giá ----

def prices(service: str, usage_types: list[str]) -> pd.DataFrame:
    """Giá theo usage type từ AWS Price List API (bậc đầu tiên, USD), để tính chi phí bằng số công bố."""
    pricing = boto3.Session().client("pricing", region_name="us-east-1")
    rows = []
    for ut in usage_types:
        for page in pricing.get_paginator("get_products").paginate(
                ServiceCode=service, Filters=[{"Type": "TERM_MATCH", "Field": "usagetype", "Value": ut}]):
            for item in page["PriceList"]:
                for term in json.loads(item)["terms"].get("OnDemand", {}).values():
                    for d in term["priceDimensions"].values():
                        if d.get("beginRange", "0") == "0":
                            rows.append({"usageType": ut, "unit": d["unit"], "usd": float(d["pricePerUnit"]["USD"]),
                                         "description": d["description"]})
    return pd.DataFrame(rows).drop_duplicates("usageType")


def pct(values, q: float) -> float | None:
    v = np.asarray([x for x in values if x is not None and not (isinstance(x, float) and np.isnan(x))], dtype=float)
    return float(np.percentile(v, q)) if len(v) else None
