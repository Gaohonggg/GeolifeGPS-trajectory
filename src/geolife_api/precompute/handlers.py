"""Handler Lambda của function `geolife-reader` (`reader`) và `geolife-precompute-dispatch` (`dispatch`).

Cùng image với function API, khác `image_config.command`. Module này không import pandas / pyarrow / mlflow, nên pha
init của hai function chỉ gồm FastAPI, boto3 và cấu hình.

- `reader`: API Gateway gọi qua route `GET /v1/users/{userId}/prediction`; Mangum đổi event HTTP API (payload v2)
  thành request cho app của `reader.create_reader_app`. Bảng trượt thì reader gọi function API (`compute`).
- `dispatch`: gọi trực tiếp (`aws lambda invoke`, `make aws-precompute`) với payload `{}` hoặc `{"users": <n>}` để
  chạy thử với ít user hơn; trả `{"run_id", "dispatched"}`.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from mangum import Mangum
from pydantic_settings import BaseSettings, SettingsConfigDict

from .dispatch import dispatch as run_dispatch
from .dispatch import read_manifest
from .compute import LambdaCompute
from .queue import SqsPrecomputeQueue
from .reader import ReaderSettings, create_reader_app
from .store import DynamoPredictionTable

log = logging.getLogger(__name__)


class DispatchSettings(BaseSettings):
    """Biến môi trường của function dispatcher."""
    model_config = SettingsConfigDict(protected_namespaces=())

    points_uri: str              # bản dữ liệu đang phục vụ; dispatcher chỉ đọc manifest.json của nó
    precompute_queue_url: str
    precompute_users: int = 100  # số user của nhóm tính sẵn
    precompute_seed: int = 42


def dispatch(event: dict, context) -> dict:
    logging.getLogger().setLevel(logging.INFO)
    s = DispatchSettings()
    n = int((event or {}).get("users", s.precompute_users))
    out = run_dispatch(read_manifest(s.points_uri), SqsPrecomputeQueue(s.precompute_queue_url), n,
                       s.precompute_seed, datetime.now(UTC))
    log.info("precompute run %s dispatched %s users", out["run_id"], out["dispatched"],
             extra={"event": "precompute_dispatch", "runId": out["run_id"], "dispatched": out["dispatched"]})
    return out


_reader = None


def reader(event: dict, context) -> dict:
    # Dựng app ở lần gọi đầu của execution environment rồi dùng lại; import module không đọc biến môi trường,
    # để test import được mà không cần cấu hình.
    global _reader
    if _reader is None:
        logging.getLogger().setLevel(logging.INFO)
        s = ReaderSettings()
        app = create_reader_app(DynamoPredictionTable(s.predictions_table), s.serving(),
                                LambdaCompute(s.api_function, s.compute_timeout_s))
        _reader = Mangum(app, lifespan="off")
    return _reader(event, context)
