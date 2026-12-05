"""Endpoint `GET /v1/users/{id}/prediction`, chạy trên function riêng `geolife-reader`: đọc bảng trước, trượt thì tính.

Reader không nạp model và không đọc điểm GPS, nên chạy với RAM nhỏ và khởi động nhanh. Khi bảng có item dùng được
(`store.unusable_reason`), một lần đọc chỉ là một `GetItem`. Khi không có, reader gọi function API tính kết quả
(`compute.LambdaCompute`); function API ghi kết quả vào bảng nên lần đọc sau trúng.

| Trường hợp | Response |
| --- | --- |
| Có item dùng được | `200`: body như response sync, `stored.hit = true` và metadata của item |
| Không có item, item của model / bản dữ liệu không còn phục vụ, item hết hạn, hoặc không đọc được bảng | function API tính: `200` với `stored.hit = false`, hoặc lỗi của request như endpoint sync (vd. `404 user_not_found`) |
| Không gọi được function API | `503 compute_unavailable` |

Mỗi lần đọc ghi một dòng log `event = "stored_lookup"`, để tính tỉ lệ đọc trúng bằng Logs Insights:

| `outcome` | Nghĩa |
| --- | --- |
| `hit` | trả item trong bảng |
| `computed` | function API tính và trả `200`; `miss` cho biết vì sao không dùng bảng |
| `error` | function API trả lỗi của request (`code`) |
| `compute_unavailable` | không gọi được function API |

`miss`: `not_stored` (không có item), `stale` (item không dùng được, `reason`), `table_unavailable`.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import FastAPI, Path, Request
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..app.errors import ApiError, add_handlers
from .compute import Compute, ComputeUnavailable
from .store import PredictionsUnavailable, PredictionTable, Serving, unusable_reason

log = logging.getLogger(__name__)


class ReaderSettings(BaseSettings):
    """Biến môi trường của function reader, do Terraform đặt theo model và bản dữ liệu đang phục vụ."""
    model_config = SettingsConfigDict(protected_namespaces=())

    predictions_table: str
    serving_model_versions: str   # registry version đang phục vụ, phân cách bằng dấu phẩy, vd. "1,3"
    data_version: str             # vd. "v_2"
    api_function: str             # ARN alias live của function API, nơi tính khi bảng trượt
    compute_timeout_s: float = 27  # chờ function API tối đa; nhỏ hơn timeout của reader để kịp trả 503

    def serving(self) -> Serving:
        versions = frozenset(int(v) for v in self.serving_model_versions.split(",") if v.strip())
        return Serving(model_versions=versions, data_version=self.data_version)


def create_reader_app(table: PredictionTable, serving: Serving, compute: Compute,
                      clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> FastAPI:
    app = FastAPI(title="GeoLife stored predictions", openapi_url=None, docs_url=None, redoc_url=None)
    add_handlers(app)

    def lookup(user_id: int, outcome: str, **fields) -> None:
        log.info("stored lookup for user %s: %s", user_id, outcome,
                 extra={"event": "stored_lookup", "userId": user_id, "outcome": outcome, **fields})

    def find(user_id: int) -> tuple[dict | None, dict]:
        """Item dùng được (None nếu không) và lý do không dùng bảng, để ghi log."""
        try:
            p = table.get(user_id)
        except PredictionsUnavailable:
            log.exception("cannot read stored prediction of user %s", user_id)
            return None, {"miss": "table_unavailable"}
        if p is None:
            return None, {"miss": "not_stored"}
        reason = unusable_reason(p, serving, clock())
        if reason is not None:
            return None, {"miss": "stale", "reason": reason, "storedModelVersion": p.model_version}
        return {**p.result, "stored": {"hit": True, **p.metadata()}}, {"modelVersion": p.model_version,
                                                                       "source": p.source}

    @app.get("/v1/users/{user_id}/prediction")
    def get_prediction(request: Request, user_id: Annotated[int, Path(ge=0)]):
        body, info = find(user_id)
        if body is not None:
            lookup(user_id, "hit", **info)
            return body
        t0 = time.perf_counter()
        try:
            r = compute(user_id)
        except ComputeUnavailable:
            log.exception("cannot compute prediction of user %s", user_id)
            lookup(user_id, "compute_unavailable", **info)
            raise ApiError(503, "compute_unavailable", "cannot compute the prediction now") from None
        info["computeMs"] = round((time.perf_counter() - t0) * 1000)
        if r["statusCode"] != 200:
            lookup(user_id, "error", code=r["error"]["code"], **info)
            raise ApiError(r["statusCode"], r["error"]["code"], r["error"]["message"])
        stored = r["stored"] or {}
        lookup(user_id, "computed", modelVersion=stored.get("model_version"), computeColdStart=r.get("coldStart"),
               **info)
        return {**r["result"], "stored": {"hit": False, **stored}}

    return app
