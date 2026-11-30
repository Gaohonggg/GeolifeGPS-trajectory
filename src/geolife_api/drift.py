"""Phát hiện drift: so phân bố input / output của các dự đoán gần đây với baseline của đúng model version.

Nguồn là dòng log `event = "prediction"` (`geolife_api.monitoring`) của function api và worker. Mỗi trường trong
`FIELDS` được so bằng PSI (population stability index) trên các bin của baseline:

    PSI = Σ_i (a_i − b_i) · ln(a_i / b_i)

với b_i, a_i là tỉ lệ dự đoán rơi vào bin i ở baseline và ở cửa sổ đang xét. Hai phân bố trùng nhau thì PSI = 0;
quy ước hay dùng: dưới 0,1 coi như không đổi, 0,1–0,2 đổi vừa, trên 0,2 đổi đáng kể.

Bin của trường liên tục chia theo phân vị 10%, 20%, …, 90% của baseline (bỏ biên trùng, vd. số ngày là số nguyên);
trường abstain là 0 / 1 nên có đúng hai bin. Mỗi bin cộng thêm `SMOOTH` khi tính tỉ lệ, để bin rỗng ở một phía
không làm PSI vô hạn.

Baseline của registry version n nằm ở `<baseline_uri>/model_v=<n>/baseline.json`: biên bin và số dự đoán mỗi bin
của từng trường, dựng từ log dự đoán của version đó trong một khoảng tham chiếu. Ghi một lần, như bản phát hành model.

Số mẫu tối thiểu. Hai mẫu lấy từ cùng một phân bố vẫn cho PSI > 0; với k bin, n_b dự đoán ở baseline và n_a ở cửa
sổ, kỳ vọng của PSI khi phân bố không đổi xấp xỉ (k − 1)(1/n_b + 1/n_a). Một trường chỉ được so khi kỳ vọng này
không quá `NOISE_PSI` (một phần tư ngưỡng alarm 0,2), để PSI vượt ngưỡng là do phân bố đổi chứ không do thiếu mẫu.

Hai cách chạy:

- Function `geolife-drift` (`handler`), EventBridge Scheduler gọi định kỳ. Mỗi lần đọc log của cửa sổ
  [now − lag − window, now − lag); `lag` chờ log tới CloudWatch Logs. Event có `start` / `end` (ISO 8601) thì dùng
  khoảng đó. Mỗi model version có log trong cửa sổ cho một dòng log `event = "drift"`; dòng có ít nhất một trường
  được so là document EMF với metric `DriftPSI` (PSI lớn nhất trong các trường) theo `ModelVersion` và không
  dimension. Alarm đọc bản không dimension: PSI lớn nhất trên mọi version.
- Ở máy dev, dựng baseline từ log của một khoảng thời gian:

      uv run python -m geolife_api.drift baseline --model-version 1 --start 2026-12-01T03:00:00Z --end ...

Module không import app hay model: pha init của function drift không nạp thư viện của model.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
from collections import defaultdict
from datetime import UTC, datetime

import numpy as np

from .monitoring import NAMESPACE

log = logging.getLogger(__name__)

# Trường được so; None: bin theo phân vị của baseline, danh sách: biên bin cố định.
FIELDS: dict[str, list[float] | None] = {
    "inputNPoints": None,
    "inputNDays": None,
    "inputMedianDtS": None,
    "inputNightFrac": None,
    "inputRogKm": None,
    "HomeAbstain": [0.5],
    "OfficeAbstain": [0.5],
    "HomeConfidence": None,      # chỉ có ở dự đoán không abstain
    "OfficeConfidence": None,
}
BINS = 10
SMOOTH = 0.5
NOISE_PSI = 0.05
BASELINE_FILE = "baseline.json"
PREDICTION_FILTER = '{ $.event = "prediction" }'


# ---- PSI ----

def values(rows: list[dict], field: str) -> np.ndarray:
    """Giá trị của `field` ở các dòng có trường đó."""
    return np.asarray([r[field] for r in rows if r.get(field) is not None], dtype=np.float64)


def bin_edges(field: str, v: np.ndarray) -> list[float]:
    """Biên trong của các bin; bin i là [edges[i−1], edges[i]), hai bin ngoài cùng mở về hai phía."""
    fixed = FIELDS[field]
    if fixed is not None:
        return list(fixed)
    return np.unique(np.quantile(v, np.arange(1, BINS) / BINS)).tolist()


def histogram(v: np.ndarray, edges: list[float]) -> np.ndarray:
    return np.bincount(np.searchsorted(edges, v, side="right"), minlength=len(edges) + 1)


def psi(base_counts, counts) -> float:
    base_counts, counts = np.asarray(base_counts, dtype=np.float64), np.asarray(counts, dtype=np.float64)
    b = (base_counts + SMOOTH) / (base_counts.sum() + SMOOTH * len(base_counts))
    a = (counts + SMOOTH) / (counts.sum() + SMOOTH * len(counts))
    return float(np.sum((a - b) * np.log(a / b)))


def min_samples(k: int, n_base: int) -> int | None:
    """Số dự đoán tối thiểu ở cửa sổ để kỳ vọng của PSI khi không drift ≤ NOISE_PSI; None: baseline quá ít mẫu."""
    if k <= 1:
        return 1
    room = NOISE_PSI / (k - 1) - 1 / n_base if n_base else 0
    return math.ceil(1 / room) if room > 0 else None


# ---- baseline ----

def build_baseline(rows: list[dict], model_version: str, source: dict) -> dict:
    """Baseline của một model version từ các dòng log dự đoán của version đó."""
    fields = {}
    for f in FIELDS:
        v = values(rows, f)
        if len(v):
            edges = bin_edges(f, v)
            fields[f] = {"edges": edges, "counts": histogram(v, edges).tolist()}
    return {"model_version": model_version, "n": len(rows), "bins": BINS, "source": source,
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"), "fields": fields}


def baseline_key(prefix: str, model_version: str) -> str:
    return f"{prefix}model_v={model_version}/{BASELINE_FILE}"


def split_uri(uri: str) -> tuple[str, str]:
    """`s3://bucket/a/b` → ("bucket", "a/b/")."""
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    prefix = prefix.strip("/")
    return bucket, f"{prefix}/" if prefix else ""


def read_baseline(s3, uri: str, model_version: str) -> dict | None:
    from botocore.exceptions import ClientError

    bucket, prefix = split_uri(uri)
    try:
        body = s3.get_object(Bucket=bucket, Key=baseline_key(prefix, model_version))["Body"].read()
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(body)


def write_baseline(s3, uri: str, baseline: dict) -> bool:
    """Ghi baseline bằng conditional write; False nếu version này đã có baseline."""
    from botocore.exceptions import ClientError

    bucket, prefix = split_uri(uri)
    try:
        s3.put_object(Bucket=bucket, Key=baseline_key(prefix, baseline["model_version"]), IfNoneMatch="*",
                      ContentType="application/json", Body=json.dumps(baseline, indent=2).encode())
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
            raise
        return False
    return True


# ---- so với baseline ----

def compare(baseline: dict, rows: list[dict]) -> dict:
    """PSI từng trường của `rows` so với `baseline`.

    Trả `{"n", "psi": {trường: PSI}, "skipped": {trường: {"n", "need"}}}`; `need` None khi baseline của trường quá ít
    mẫu để so ở bất kỳ cỡ cửa sổ nào.
    """
    out = {"n": len(rows), "psi": {}, "skipped": {}}
    for f, spec in baseline["fields"].items():
        v = values(rows, f)
        base = np.asarray(spec["counts"])
        need = min_samples(len(base), int(base.sum()))
        if need is None or len(v) < need:
            out["skipped"][f] = {"n": len(v), "need": need}
        else:
            out["psi"][f] = round(psi(base, histogram(v, spec["edges"])), 4)
    return out


def evaluate(model_version: str, baseline: dict | None, rows: list[dict]) -> dict:
    """Kết quả của một model version trong một cửa sổ; có `DriftPSI` khi ít nhất một trường được so."""
    if baseline is None:
        return {"ModelVersion": model_version, "status": "no_baseline", "n": len(rows)}
    result = {"ModelVersion": model_version, **compare(baseline, rows)}
    if result["psi"]:
        result["status"] = "ok"
        result["DriftPSI"] = max(result["psi"].values())
    else:
        result["status"] = "insufficient_samples"
    return result


def record(result: dict, start_ms: int, end_ms: int) -> dict:
    """Ghi một dòng log `drift`; có `DriftPSI` thì dòng là document EMF. Trả các trường đã ghi."""
    fields = {"event": "drift", "windowStart": iso(start_ms), "windowEnd": iso(end_ms), **result}
    if "DriftPSI" in result:
        fields["_aws"] = {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{"Namespace": NAMESPACE, "Dimensions": [["ModelVersion"], []],
                                   "Metrics": [{"Name": "DriftPSI", "Unit": "None"}]}],
        }
    log.info("drift model v%s: %s, %d predictions, max PSI %s", result["ModelVersion"], result["status"],
             result["n"], result.get("DriftPSI", "-"), extra=fields)
    return fields


# ---- đọc log ----

def read_predictions(logs, groups: list[str], start_ms: int, end_ms: int) -> list[dict]:
    """Dòng log dự đoán có thời điểm trong [start_ms, end_ms) của các log group."""
    rows = []
    for group in groups:
        pages = logs.get_paginator("filter_log_events").paginate(
            logGroupName=group, startTime=start_ms, endTime=end_ms - 1, filterPattern=PREDICTION_FILTER)
        for page in pages:
            rows += [json.loads(e["message"]) for e in page["events"]]
    return rows


def by_version(rows: list[dict]) -> dict[str, list[dict]]:
    out = defaultdict(list)
    for r in rows:
        out[str(r.get("ModelVersion"))].append(r)
    return dict(out)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_ms(value: str) -> int:
    t = datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError(f"{value}: thiếu múi giờ, vd. 2026-12-01T03:00:00Z")
    return int(t.timestamp() * 1000)


# ---- function Lambda ----

class Job:
    """Một lần tính drift trên cửa sổ thời gian, cho mọi model version có log trong cửa sổ."""

    def __init__(self, logs, s3, log_groups: list[str], baseline_uri: str, window_s: float, lag_s: float):
        self.logs, self.s3 = logs, s3
        self.log_groups, self.baseline_uri = log_groups, baseline_uri
        self.window_s, self.lag_s = window_s, lag_s
        self._baselines: dict[str, dict] = {}   # baseline bất biến; version chưa có baseline thì đọc lại lần sau

    def baseline(self, model_version: str) -> dict | None:
        if model_version not in self._baselines:
            b = read_baseline(self.s3, self.baseline_uri, model_version)
            if b is None:
                return None
            self._baselines[model_version] = b
        return self._baselines[model_version]

    def window(self, event: dict, now_ms: int) -> tuple[int, int]:
        if event.get("start") and event.get("end"):
            return parse_ms(event["start"]), parse_ms(event["end"])
        end = now_ms - int(self.lag_s * 1000)
        return end - int(self.window_s * 1000), end

    def run(self, event: dict, now_ms: int) -> dict:
        start, end = self.window(event, now_ms)
        rows = read_predictions(self.logs, self.log_groups, start, end)
        results = []
        for version, vrows in sorted(by_version(rows).items()):
            result = evaluate(version, self.baseline(version), vrows)
            record(result, start, end)
            results.append(result)
        return {"windowStart": iso(start), "windowEnd": iso(end), "versions": results}


_job: Job | None = None


def handler(event: dict, context) -> dict:
    global _job
    if _job is None:
        import boto3

        logging.getLogger().setLevel(logging.INFO)
        _job = Job(boto3.client("logs"), boto3.client("s3"), os.environ["DRIFT_LOG_GROUPS"].split(","),
                   os.environ["DRIFT_BASELINE_URI"], float(os.environ.get("DRIFT_WINDOW_S", 1800)),
                   float(os.environ.get("DRIFT_LAG_S", 60)))
    return _job.run(event or {}, int(time.time() * 1000))


# ---- dựng baseline ở máy dev ----

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["baseline"])
    ap.add_argument("--model-version", required=True, help="registry version")
    ap.add_argument("--start", required=True, help="ISO 8601 có múi giờ, vd. 2026-12-01T03:00:00Z")
    ap.add_argument("--end", required=True)
    ap.add_argument("--log-groups", nargs="+", default=["/aws/lambda/geolife-api", "/aws/lambda/geolife-worker"])
    ap.add_argument("--bucket", help="mặc định geolife-<account_id>-artifacts")
    a = ap.parse_args(argv)

    import boto3

    from geolife.publish import default_bucket   # chỉ có ở máy dev, không có trong image

    session = boto3.Session()
    start, end = parse_ms(a.start), parse_ms(a.end)
    rows = by_version(read_predictions(session.client("logs"), a.log_groups, start, end)).get(a.model_version, [])
    if not rows:
        raise SystemExit(f"không có dòng log dự đoán của v{a.model_version} trong [{a.start}, {a.end})")
    baseline = build_baseline(rows, a.model_version, {"log_groups": a.log_groups, "start": iso(start),
                                                      "end": iso(end)})
    uri = f"s3://{a.bucket or default_bucket(session)}/monitoring/baseline"
    for f, spec in baseline["fields"].items():
        n = sum(spec["counts"])
        print(f"{f:18s} n = {n:5d}, {len(spec['counts'])} bin, cửa sổ cần ≥ {min_samples(len(spec['counts']), n)}")
    if not write_baseline(session.client("s3"), uri, baseline):
        raise SystemExit(f"{uri}/model_v={a.model_version}/ đã có baseline; baseline ghi một lần")
    print(f"{uri}/model_v={a.model_version}/{BASELINE_FILE}: {baseline['n']} dự đoán")


if __name__ == "__main__":
    main()
