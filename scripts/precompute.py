"""Chạy lần tính sẵn và xem trạng thái của bảng kết quả lưu sẵn.

    uv run python scripts/precompute.py run [--users N] [--no-wait]   # make aws-precompute
    uv run python scripts/precompute.py status                        # make aws-precompute-status

`run` gọi function dispatcher (chọn nhóm user, gửi message), rồi chờ tới khi mọi user của lần chạy có item trong
bảng hoặc hàng đợi không còn message, in thời gian và số item theo model version. `status` đếm item của bảng theo
nguồn ghi, model version và lần chạy, cùng số message trên hàng đợi tính sẵn và DLQ.

Tên function, bảng và hàng đợi lấy từ output của stack app.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime

import boto3

from geolife.paths import ROOT

APP_DIR = ROOT / "infra" / "app"
STALL_S = 30


def tf_outputs() -> dict:
    out = subprocess.run(["terraform", f"-chdir={APP_DIR}", "output", "-json"], check=True, capture_output=True,
                         text=True).stdout
    return {k: v["value"] for k, v in json.loads(out).items()}


def scan(db, table: str) -> list[dict]:
    """Mọi item của bảng, chỉ các cột dùng để đếm (bảng tối đa vài trăm item)."""
    items = []
    for page in db.get_paginator("scan").paginate(
            TableName=table, ProjectionExpression="user_id, #s, model_version, data_version, run_id, expires_at",
            ExpressionAttributeNames={"#s": "source"}):
        items += [{k: next(iter(v.values())) for k, v in it.items()} for it in page["Items"]]
    return items


def queue_counts(sqs, url: str) -> tuple[int, int]:
    """Số message đang hiện và đang được xử lý."""
    a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    return int(a["ApproximateNumberOfMessages"]), int(a["ApproximateNumberOfMessagesNotVisible"])


def run(session, out: dict, users: int | None, wait: bool, timeout_s: float) -> None:
    payload = {} if users is None else {"users": users}
    t0 = time.monotonic()
    r = session.client("lambda").invoke(FunctionName=out["precompute_function_name"], Payload=json.dumps(payload))
    body = json.loads(r["Payload"].read())
    if "FunctionError" in r:
        raise SystemExit(f"dispatcher lỗi: {body}")
    run_id, n = body["run_id"], body["dispatched"]
    print(f"run_id {run_id}: đã gửi {n} message ({time.monotonic() - t0:.1f}s)")
    if not wait:
        return
    db, sqs = session.client("dynamodb"), session.client("sqs")
    # Số message của SQS là số xấp xỉ, cập nhật trễ vài giây đến cả phút: hàng đợi báo trống chưa có nghĩa lần chạy đã
    # xong. Dừng khi đủ item, hoặc khi hàng đợi báo trống và không có item mới trong STALL_S giây (các user còn lại lỗi
    # input hoặc đang chờ thử lại).
    last_progress, done = time.monotonic(), []
    while time.monotonic() - t0 < timeout_s:
        current = [i for i in scan(db, out["predictions_table"]) if i.get("run_id") == run_id]
        if len(current) > len(done):
            last_progress = time.monotonic()
        done = current
        visible, in_flight = queue_counts(sqs, out["precompute_queue_url"])
        print(f"  {time.monotonic() - t0:6.1f}s  xong {len(done)}/{n}, hàng đợi {visible} chờ, {in_flight} đang chạy")
        if len(done) >= n or (visible == in_flight == 0 and time.monotonic() - last_progress > STALL_S):
            break
        time.sleep(2)
    by_model = Counter(int(i["model_version"]) for i in done)
    print(f"xong {len(done)}/{n} user sau {time.monotonic() - t0:.1f}s; theo model version: {dict(sorted(by_model.items()))}")
    dlq = sum(queue_counts(sqs, out["precompute_dlq_url"]))
    if len(done) < n:
        print(f"{n - len(done)} user không có item của lần chạy này (lỗi của input hoặc đang thử lại); DLQ: {dlq}")


def status(session, out: dict) -> None:
    items = scan(session.client("dynamodb"), out["predictions_table"])
    now = int(datetime.now(UTC).timestamp())
    expired = sum(int(i["expires_at"]) <= now for i in items)
    print(f"bảng {out['predictions_table']}: {len(items)} item, {expired} đã hết hạn")
    print(f"  model đang phục vụ: {out['serving_model_versions']}")
    for name, key in (("nguồn ghi", "source"), ("model version", "model_version"), ("bản dữ liệu", "data_version")):
        print(f"  theo {name}: {dict(sorted(Counter(i[key] for i in items).items()))}")
    runs = Counter(i["run_id"] for i in items if "run_id" in i)
    for run_id, n in sorted(runs.items())[-5:]:
        print(f"  lần chạy {run_id}: {n} item")
    sqs = session.client("sqs")
    for label, key in (("hàng đợi", "precompute_queue_url"), ("DLQ", "precompute_dlq_url")):
        visible, in_flight = queue_counts(sqs, out[key])
        print(f"{label}: {visible} chờ, {in_flight} đang xử lý")


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="gọi dispatcher, chờ lần chạy xong")
    r.add_argument("--users", type=int, help="số user (mặc định: PRECOMPUTE_USERS của dispatcher)")
    r.add_argument("--no-wait", action="store_true", help="gửi message xong thì thoát")
    r.add_argument("--timeout", type=float, default=600, help="chờ tối đa chừng này giây")
    sub.add_parser("status", help="đếm item của bảng, message trên hàng đợi và DLQ")
    a = ap.parse_args(argv)

    session = boto3.Session(region_name=os.environ.get("AWS_REGION"))
    out = tf_outputs()
    if a.cmd == "run":
        run(session, out, a.users, not a.no_wait, a.timeout)
    else:
        status(session, out)


if __name__ == "__main__":
    main()
