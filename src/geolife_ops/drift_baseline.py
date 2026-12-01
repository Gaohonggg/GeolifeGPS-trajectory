"""Dựng baseline drift của một registry version từ log dự đoán của một khoảng thời gian, rồi ghi lên S3.

    uv run python -m geolife_ops.drift_baseline --model-version 1 --start 2026-12-01T03:00:00Z --end ...

Khoảng [start, end) là traffic tham chiếu, được coi là bình thường, của đúng version đó. Version mới có baseline
trước khi nhận traffic: gửi request thẳng vào Lambda version chứa nó trong khoảng đó (`measure_aws/drift.ipynb`, B2).
Baseline ghi một lần vào `s3://<bucket>/monitoring/baseline/model_v=<n>/baseline.json`; định dạng và cách so ở
`geolife_api.monitoring.drift`.
"""
from __future__ import annotations

import argparse

import boto3

from geolife.publish import default_bucket
from geolife_api.monitoring.prediction_log import drift

LOG_GROUPS = ["/aws/lambda/geolife-api", "/aws/lambda/geolife-worker"]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-version", required=True, help="registry version")
    ap.add_argument("--start", required=True, help="ISO 8601 có múi giờ, vd. 2026-12-01T03:00:00Z")
    ap.add_argument("--end", required=True)
    ap.add_argument("--log-groups", nargs="+", default=LOG_GROUPS)
    ap.add_argument("--bucket", help="mặc định geolife-<account_id>-artifacts")
    a = ap.parse_args(argv)

    session = boto3.Session()
    start, end = drift.parse_ms(a.start), drift.parse_ms(a.end)
    rows = drift.by_version(drift.read_predictions(session.client("logs"), a.log_groups, start, end))
    rows = rows.get(a.model_version, [])
    if not rows:
        raise SystemExit(f"không có dòng log dự đoán của v{a.model_version} trong [{a.start}, {a.end})")
    baseline = drift.build_baseline(rows, a.model_version, {"log_groups": a.log_groups, "start": drift.iso(start),
                                                            "end": drift.iso(end)})
    for f, spec in baseline["fields"].items():
        n = sum(spec["counts"])
        print(f"{f:18s} n = {n:5d}, {len(spec['counts'])} bin, "
              f"cửa sổ cần ≥ {drift.min_samples(len(spec['counts']), n)}")
    uri = f"s3://{a.bucket or default_bucket(session)}/monitoring/baseline"
    if not drift.write_baseline(session.client("s3"), uri, baseline):
        raise SystemExit(f"{uri}/model_v={a.model_version}/ đã có baseline; baseline ghi một lần")
    print(f"{uri}/model_v={a.model_version}/{drift.BASELINE_FILE}: {baseline['n']} dự đoán")


if __name__ == "__main__":
    main()
