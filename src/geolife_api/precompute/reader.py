"""Endpoint đọc kết quả lưu sẵn: `GET /v1/users/{id}/prediction`, chạy trên function riêng `geolife-reader`.

Reader không nạp model và không đọc điểm GPS: một lần đọc là một `GetItem` trên bảng kết quả. Vì vậy reader chạy với
RAM nhỏ, khởi động nhanh, và không chiếm concurrency của function API (nơi pha init chờ nạp model).

| Trường hợp | Response |
| --- | --- |
| Có item và còn dùng được (`store.unusable_reason`) | `200`: body như response sync, thêm trường `precomputed` |
| Không có item | `404 not_precomputed` |
| Item của model / bản dữ liệu không còn phục vụ, hoặc đã hết hạn | `404 precomputed_stale` |
| Không đọc được bảng | `503 precomputed_unavailable` |

`404` ở đây nghĩa là chưa có kết quả lưu sẵn, không phải user không tồn tại. Mọi response khác `200` thì client gọi
`POST /v1/users/{id}/predictions` (sync), endpoint này trả lỗi đúng của user (vd. `user_not_found`) nếu có.

Mỗi lần đọc ghi một dòng log `event = "precomputed_lookup"` với `outcome` (`hit`, `not_precomputed`,
`precomputed_stale`, `precomputed_unavailable`), để tính tỉ lệ đọc được bằng Logs Insights.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import FastAPI, Path, Request
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..app.errors import ApiError, add_handlers
from .store import PredictionsUnavailable, PredictionTable, Serving, unusable_reason

log = logging.getLogger(__name__)


class ReaderSettings(BaseSettings):
    """Biến môi trường của function reader, do Terraform đặt theo model và bản dữ liệu đang phục vụ."""
    model_config = SettingsConfigDict(protected_namespaces=())

    predictions_table: str
    serving_model_versions: str   # registry version đang phục vụ, phân cách bằng dấu phẩy, vd. "1,3"
    data_version: str             # vd. "v_2"

    def serving(self) -> Serving:
        versions = frozenset(int(v) for v in self.serving_model_versions.split(",") if v.strip())
        return Serving(model_versions=versions, data_version=self.data_version)


def create_reader_app(table: PredictionTable, serving: Serving,
                      clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> FastAPI:
    app = FastAPI(title="GeoLife precomputed predictions", openapi_url=None, docs_url=None, redoc_url=None)
    add_handlers(app)

    def lookup(user_id: int, outcome: str, **fields) -> None:
        log.info("precomputed lookup for user %s: %s", user_id, outcome,
                 extra={"event": "precomputed_lookup", "userId": user_id, "outcome": outcome, **fields})

    @app.get("/v1/users/{user_id}/prediction")
    def get_prediction(request: Request, user_id: Annotated[int, Path(ge=0)]):
        try:
            p = table.get(user_id)
        except PredictionsUnavailable:
            log.exception("cannot read stored prediction of user %s", user_id)
            lookup(user_id, "precomputed_unavailable")
            raise ApiError(503, "precomputed_unavailable", "stored predictions are unavailable") from None
        if p is None:
            lookup(user_id, "not_precomputed")
            raise ApiError(404, "not_precomputed", f"no stored prediction for user {user_id}")
        reason = unusable_reason(p, serving, clock())
        if reason is not None:
            lookup(user_id, "precomputed_stale", modelVersion=p.model_version, source=p.source)
            raise ApiError(404, "precomputed_stale", reason)
        lookup(user_id, "hit", modelVersion=p.model_version, source=p.source)
        return {**p.result, "precomputed": p.metadata()}

    return app
