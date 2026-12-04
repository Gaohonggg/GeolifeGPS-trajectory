"""Dispatcher của một lần chạy tính sẵn: chọn nhóm user, gửi mỗi user một message.

Nhóm user không lưu thành file: dispatcher lấy mẫu `n` user từ `users[]` trong `manifest.json` của bản dữ liệu đang
phục vụ, với seed cố định. Cùng manifest và cùng seed thì luôn ra cùng nhóm; đổi bản dữ liệu thì nhóm được chọn lại
từ danh sách user của bản đó. Dispatcher chỉ đọc manifest (danh sách user, không có điểm GPS); điểm của từng user do
worker đọc khi chạy model.

`run_id` là giờ dispatcher chạy, theo định dạng thời gian của bảng job (`iso_ms`), ghi vào item để biết item thuộc
lần chạy nào.
"""
from __future__ import annotations

import json
import random
from datetime import datetime
from pathlib import Path

import boto3

from ..jobs.store import iso_ms
from .queue import PrecomputeMessage, SqsPrecomputeQueue

MANIFEST = "manifest.json"


def read_manifest(points_uri: str, s3=None) -> dict:
    """`manifest.json` của bản dữ liệu ở `s3://<bucket>/<prefix>` hoặc một thư mục local."""
    if not points_uri.startswith("s3://"):
        return json.loads((Path(points_uri) / MANIFEST).read_text())
    bucket, _, prefix = points_uri.removeprefix("s3://").partition("/")
    key = f"{prefix.strip('/')}/{MANIFEST}" if prefix.strip("/") else MANIFEST
    body = (s3 or boto3.client("s3")).get_object(Bucket=bucket, Key=key)["Body"].read()
    return json.loads(body)


def choose_users(manifest: dict, n: int, seed: int) -> list[int]:
    """`n` user ngẫu nhiên (seed cố định) trong manifest, sort tăng dần; manifest ít hơn `n` user thì lấy hết.

    Danh sách user được sort trước khi lấy mẫu, để kết quả không phụ thuộc thứ tự user trong manifest.
    """
    users = sorted(int(u["user"]) for u in manifest["users"])
    return sorted(random.Random(seed).sample(users, min(n, len(users))))


def dispatch(manifest: dict, queue: SqsPrecomputeQueue, n: int, seed: int, now: datetime) -> dict:
    """Gửi message cho nhóm user; trả `run_id` và số message đã gửi."""
    run_id = iso_ms(now)
    users = choose_users(manifest, n, seed)
    queue.send_all([PrecomputeMessage(run_id, u) for u in users])
    return {"run_id": run_id, "dispatched": len(users)}
