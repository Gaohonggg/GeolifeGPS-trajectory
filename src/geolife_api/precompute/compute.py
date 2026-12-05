"""Reader yêu cầu function API tính kết quả của một user khi bảng không có item dùng được.

Reader gọi thẳng alias `live` của function API (`lambda:InvokeFunction`, không qua API Gateway), nên model được chọn
theo canary như request sync. Event và response là JSON:

| | Dạng |
| --- | --- |
| Event | `{"kind": "compute", "user_id": 5}` |
| Thành công | `{"statusCode": 200, "result": <UserPrediction>, "stored": <metadata của item> \\| null, "coldStart": bool}` |
| Lỗi của request | `{"statusCode": 4xx \\| 5xx, "error": {"code", "message"}}`, cùng mã lỗi với endpoint sync |

`stored` là null khi ghi bảng lỗi: kết quả vẫn được trả, lần đọc sau tính lại. Function API nhận event này trong
`geolife_api.lambda_handlers` và chạy `geolife_api.app.main.predict_and_store` như endpoint sync.

Module này chỉ dùng boto3: reader không import pandas / mlflow.
"""
from __future__ import annotations

import json
from typing import Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

KIND = "compute"


def compute_event(user_id: int) -> dict:
    return {"kind": KIND, "user_id": user_id}


def is_compute_event(event: object) -> bool:
    return isinstance(event, dict) and event.get("kind") == KIND


class ComputeUnavailable(Exception):
    """Không gọi được function API hoặc function lỗi trước khi trả response (timeout, hết RAM, bị throttle)."""


class Compute(Protocol):
    def __call__(self, user_id: int) -> dict:
        """Response của function API (bảng trên). Lỗi khi gọi báo bằng `ComputeUnavailable`."""


class LambdaCompute:
    """Gọi function API đồng bộ (`RequestResponse`) và chờ tới `timeout_s` giây."""

    def __init__(self, function: str, timeout_s: float, client=None):
        self.function = function
        # Không thử lại: lần gọi hết giờ có thể vẫn đang chạy model, gọi lại sẽ tính hai lần.
        self.client = client or boto3.client("lambda", config=Config(
            connect_timeout=2, read_timeout=timeout_s, retries={"mode": "standard", "total_max_attempts": 1}))

    def __call__(self, user_id: int) -> dict:
        try:
            r = self.client.invoke(FunctionName=self.function, Payload=json.dumps(compute_event(user_id)))
            payload = json.loads(r["Payload"].read())
        except (BotoCoreError, ClientError, ValueError) as e:
            raise ComputeUnavailable(f"invoke {self.function}: {e}") from e
        if "FunctionError" in r:
            raise ComputeUnavailable(f"{self.function} failed: {payload}")
        return payload
