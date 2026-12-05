"""Bảng kết quả lưu sẵn (`geolife-predictions`): mỗi user một item, là kết quả gần nhất trên toàn bộ điểm của user.

Ba nguồn ghi cùng một dạng item:

| `source` | Ai ghi | Khi nào |
| --- | --- | --- |
| `precompute` | worker, nhánh tính sẵn | mỗi lần chạy, cho từng user trong nhóm; có `run_id` của lần chạy |
| `read_miss` | function API, khi reader gọi | `GET /v1/users/{id}/prediction` không có item dùng được |
| `sync` | endpoint `POST /v1/users/{id}/predictions` | request không có `start` / `end` |

Lần ghi sau thay item trước, không có điều kiện: cùng model và cùng bản dữ liệu cho cùng kết quả, nên thứ tự ghi chỉ
quyết định `model_version` của item khi hai model cùng được phục vụ (canary). Reader kiểm item trước khi trả
(`unusable_reason`), nên một item ghi bởi model không còn phục vụ chỉ làm reader tính lại, không trả kết quả sai.

Item còn dùng được khi:
- `model_version` thuộc các model đang phục vụ: champion, và challenger khi đang canary;
- `data_version` trùng bản dữ liệu đang phục vụ;
- `expires_at` chưa tới. Cột này cũng là cột TTL, nhưng DynamoDB xoá item hết hạn trong nền, có thể trễ nhiều giờ,
  nên reader tự so với giờ hiện tại.

`result` lưu dạng chuỗi JSON như bảng job: kiểu Number của DynamoDB đọc ra thành `Decimal`, còn chuỗi JSON giữ
nguyên số thực như response của endpoint sync.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ..jobs.store import iso_ms, parse_iso_ms

SOURCES = ("precompute", "read_miss", "sync")

# Một lần đọc / ghi chậm thì bỏ sớm: reader chuyển sang tính, người ghi không giữ response lại.
CLIENT_CONFIG = Config(connect_timeout=1, read_timeout=1, retries={"mode": "standard", "max_attempts": 2})


class PredictionsUnavailable(Exception):
    """Không đọc / ghi được bảng kết quả."""


@dataclass(frozen=True)
class StoredPrediction:
    user_id: int
    result: dict              # body của response sync (schema UserPrediction)
    model_version: int        # registry version của model đã chạy
    data_version: str         # bản dữ liệu điểm, vd. "v_2"
    source: str               # SOURCES
    computed_at: datetime
    expires_at: datetime
    run_id: str | None = None  # chỉ có khi source = "precompute"

    def metadata(self) -> dict:
        """Trường `stored` của response đọc: item được ghi bởi ai, khi nào, bằng model và bản dữ liệu nào."""
        meta = {"source": self.source, "computed_at": iso_ms(self.computed_at),
                "expires_at": iso_ms(self.expires_at), "model_version": self.model_version,
                "data_version": self.data_version}
        if self.run_id is not None:
            meta["run_id"] = self.run_id
        return meta


@dataclass(frozen=True)
class Serving:
    """Model và bản dữ liệu đang phục vụ: item của model / bản dữ liệu khác không được trả."""
    model_versions: frozenset[int]
    data_version: str


def unusable_reason(p: StoredPrediction, serving: Serving, now: datetime) -> str | None:
    """Lý do item không được trả (dùng làm message của lỗi), None nếu item dùng được."""
    if p.model_version not in serving.model_versions:
        versions = ", ".join(str(v) for v in sorted(serving.model_versions))
        return f"stored result was made by model version {p.model_version}; serving model versions: {versions}"
    if p.data_version != serving.data_version:
        return f"stored result was made on data {p.data_version}; serving data {serving.data_version}"
    if p.expires_at <= now:
        return f"stored result expired at {iso_ms(p.expires_at)}"
    return None


def data_version(points_uri: str) -> str:
    """Tên bản dữ liệu từ `POINTS_URI` (`s3://…/data/serving/v_2` → `v_2`)."""
    return PurePosixPath(points_uri.rstrip("/")).name


class PredictionTable(Protocol):
    """Bảng kết quả. Lỗi đọc / ghi báo bằng `PredictionsUnavailable`."""

    def put(self, p: StoredPrediction) -> None: ...

    def get(self, user_id: int) -> StoredPrediction | None: ...


def _to_item(p: StoredPrediction) -> dict:
    item = {
        "user_id": {"N": str(p.user_id)},
        "result": {"S": json.dumps(p.result)},
        "model_version": {"N": str(p.model_version)},
        "data_version": {"S": p.data_version},
        "source": {"S": p.source},
        "computed_at": {"S": iso_ms(p.computed_at)},
        "expires_at": {"N": str(int(p.expires_at.timestamp()))},
    }
    if p.run_id is not None:
        item["run_id"] = {"S": p.run_id}
    return item


def _from_item(item: dict) -> StoredPrediction:
    return StoredPrediction(
        user_id=int(item["user_id"]["N"]),
        result=json.loads(item["result"]["S"]),
        model_version=int(item["model_version"]["N"]),
        data_version=item["data_version"]["S"],
        source=item["source"]["S"],
        computed_at=parse_iso_ms(item["computed_at"]["S"]),
        expires_at=datetime.fromtimestamp(int(item["expires_at"]["N"]), UTC),
        run_id=item["run_id"]["S"] if "run_id" in item else None,
    )


class DynamoPredictionTable:
    """Bảng có khoá chính `user_id` (Number), cột TTL `expires_at` (epoch giây)."""

    def __init__(self, table: str, client=None):
        self.table = table
        self.db = client or boto3.client("dynamodb", config=CLIENT_CONFIG)

    def put(self, p: StoredPrediction) -> None:
        try:
            self.db.put_item(TableName=self.table, Item=_to_item(p))
        except (BotoCoreError, ClientError) as e:
            raise PredictionsUnavailable(f"put_item on {self.table}: {e}") from e

    def get(self, user_id: int) -> StoredPrediction | None:
        # Đọc eventually consistent (một nửa chi phí): item được ghi trước lúc client đọc nhiều giây trở lên.
        try:
            r = self.db.get_item(TableName=self.table, Key={"user_id": {"N": str(user_id)}})
        except (BotoCoreError, ClientError) as e:
            raise PredictionsUnavailable(f"get_item on {self.table}: {e}") from e
        return _from_item(r["Item"]) if "Item" in r else None


class PredictionRecorder:
    """Ghi kết quả của một function. Model và bản dữ liệu cố định trong một execution environment."""

    def __init__(self, table: PredictionTable, model_version: int, data_version: str, ttl_days: float):
        self.table = table
        self.model_version = model_version
        self.data_version = data_version
        self.ttl = timedelta(days=ttl_days)

    def record(self, result: dict, *, source: str, now: datetime, run_id: str | None = None) -> StoredPrediction:
        if source not in SOURCES:
            raise ValueError(source)
        # Làm tròn theo độ chính xác của item (computed_at tới ms, expires_at tới giây), để đối tượng trả về giống
        # hệt đối tượng đọc lại từ bảng.
        computed_at = now.replace(microsecond=now.microsecond // 1000 * 1000)
        p = StoredPrediction(user_id=result["user_id"], result=result, model_version=self.model_version,
                             data_version=self.data_version, source=source, computed_at=computed_at,
                             expires_at=(computed_at + self.ttl).replace(microsecond=0), run_id=run_id)
        self.table.put(p)
        return p
