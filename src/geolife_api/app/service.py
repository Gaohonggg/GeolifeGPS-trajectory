"""Logic dự đoán, không phụ thuộc HTTP; endpoint sync và worker của job dùng chung."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

import pandas as pd

from .errors import ApiError
from .model import LoadedModel
from ..monitoring.prediction_log import Monitor, Timer, input_summary

log = logging.getLogger(__name__)


class DataUnavailable(Exception):
    """Nguồn điểm không đọc được (mất kết nối, thiếu quyền); khác với user không tồn tại."""


class PointStore(Protocol):
    """Nguồn điểm GPS theo user. Lỗi khi đọc nguồn báo bằng `DataUnavailable`."""

    def ping(self) -> bool:
        """Nguồn có đọc được không."""

    def user_exists(self, user_id: int) -> bool: ...

    def fetch_points(self, user_id: int, start: datetime | None = None, end: datetime | None = None) -> pd.DataFrame:
        """Điểm trong [start, end), sort theo thời gian, ts_utc dạng naive UTC; cột theo geolife.models.base.POINT_COLS."""


def parse_time(name: str, value: str | None) -> datetime | None:
    """ISO 8601 bắt buộc có offset (`2008-10-23T02:53:04Z`); không nhận Unix timestamp."""
    if value is None:
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        raise ApiError(400, "invalid_request", f"{name} must be an ISO 8601 date-time, e.g. 2008-10-23T02:53:04Z") from None
    if t.tzinfo is None:
        raise ApiError(400, "invalid_request", f"{name} must include a UTC offset, e.g. 2008-10-23T02:53:04Z")
    try:
        # thời điểm sát năm 1 hoặc năm 9999 tràn khỏi khoảng của datetime khi đổi sang UTC
        return t.astimezone(UTC)
    except OverflowError:
        raise ApiError(400, "invalid_request", f"{name} is out of range") from None


def check_time_range(start: datetime | None, end: datetime | None) -> None:
    if start is not None and end is not None and start >= end:
        raise ApiError(400, "invalid_time_range", "start must be before end")


def _iso(ts: pd.Timestamp) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def check_request(store: PointStore, user_id: int, start: str | None = None,
                  end: str | None = None) -> tuple[datetime | None, datetime | None]:
    """Kiểm tham số và user tồn tại, trước khi đọc điểm; trả [start, end) đã đổi sang UTC."""
    start_t, end_t = parse_time("start", start), parse_time("end", end)
    check_time_range(start_t, end_t)
    try:
        exists = store.user_exists(user_id)
    except DataUnavailable:
        log.exception("point data unavailable for user %s", user_id)
        raise ApiError(503, "data_unavailable", "point data is unavailable") from None
    if not exists:
        raise ApiError(404, "user_not_found", f"user {user_id} not found")
    return start_t, end_t


def predict_user(store: PointStore, model: LoadedModel, user_id: int, start: str | None = None,
                 end: str | None = None, *, monitor: Monitor | None = None, source: str = "sync",
                 on_stage: Callable[[str], None] | None = None) -> dict:
    """Dự đoán home / office của một user. Có `monitor`: ghi dòng log dự đoán khi thành công (`geolife_api.monitoring.prediction_log`).

    `on_stage(stage)` được gọi khi bắt đầu mỗi bước: `reading_points` (kiểm user, đọc điểm), `predicting` (chạy model).
    Worker dùng để ghi tiến độ của job; endpoint sync không truyền.
    """
    stage = on_stage or (lambda _: None)
    timer = Timer()
    stage("reading_points")
    start, end = check_request(store, user_id, start, end)
    timer.lap("check")
    try:
        points = store.fetch_points(user_id, start, end)
    except DataUnavailable:
        log.exception("point data unavailable for user %s", user_id)
        raise ApiError(503, "data_unavailable", "point data is unavailable") from None
    if points.empty:
        raise ApiError(404, "no_points", f"user {user_id} has no points between {_bound(start)} and {_bound(end)}")
    timer.lap("s3Read")
    stage("predicting")
    result = {
        "user_id": user_id,
        "n_points": len(points),
        "time_range": {"start": _iso(points.ts_utc.iloc[0]), "end": _iso(points.ts_utc.iloc[-1])},
        "model": model.info.model_dump(),
        **model.predict(points),
    }
    timer.lap("inference")
    if monitor is not None:
        summary = input_summary(points)
        timer.lap("summary")
        monitor.record(source=source, user_id=user_id, result=result, summary=summary, timer=timer)
    return result


def _bound(t: datetime | None) -> str:
    return "-" if t is None else t.isoformat()
