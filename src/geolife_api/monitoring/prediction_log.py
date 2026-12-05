"""Log dự đoán và metric của app.

Mỗi lần dự đoán thành công (endpoint sync, job, lần chạy tính sẵn) ghi đúng một dòng log `event = "prediction"`. Dòng này có hai vai:

- Log dự đoán: model đã chạy, tóm tắt input, output, thời gian. Đọc bằng CloudWatch Logs Insights; job drift so phân
  bố của các trường `input*` / output với baseline của đúng registry version.
- Metric: dòng có khoá `_aws` theo Embedded Metric Format (EMF), CloudWatch tách các trường trong `_aws.CloudWatchMetrics`
  thành metric namespace `Geolife` mà không cần gọi `PutMetricData`.

Function đặt định dạng log JSON. Formatter JSON của runtime (awslambdaric) đưa các trường `extra` của `logging` lên cấp
ngoài cùng của dòng log, nên một lời gọi `log.info(..., extra=...)` cho ra một document EMF hợp lệ.

Dimension của metric: `Function` (api / worker) và `ModelVersion` (registry version, lấy từ `MODEL_URI`). Không thêm
dimension theo user hay lý do abstain: mỗi tổ hợp giá trị dimension là một metric riêng, tính tiền riêng.

Tóm tắt input không phụ thuộc model, để hai model version so được trên cùng thang:

| Trường | Cách tính |
| --- | --- |
| `nPoints` | số điểm sau khi lọc theo `start` / `end` |
| `nDays` | số ngày local khác nhau có điểm |
| `medianDtS` | trung vị khoảng thời gian giữa hai điểm liên tiếp (giây) |
| `nightFrac` | tỉ lệ điểm có giờ local trong [22h, 6h) |
| `rogKm` | bán kính hồi chuyển quanh trung vị toạ độ (km), cùng định nghĩa ở EDA mục 9 |
"""
from __future__ import annotations

import contextvars
import logging
import re
import time

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

NAMESPACE = "Geolife"
NIGHT_HOURS = (22, 6)     # [22h, 6h) local; cố định, không theo khung đêm của từng model
EARTH_R = 6_371_008.8     # m, như geolife.geo

# Thông tin của lần gọi Lambda hiện tại, do handler đặt: `lambdaVersion`, `coldStart`.
# Một execution environment chỉ xử lý một lần gọi tại một thời điểm.
invocation: contextvars.ContextVar[dict] = contextvars.ContextVar("invocation", default={})


def registry_version(model_uri: str) -> str | None:
    """Registry version trong `s3://…/v=<n>/model` hoặc `models:/<name>/<n>`; None nếu không nhận ra."""
    m = re.search(r"/v=(\d+)(?:/|$)", model_uri) or re.match(r"models:/[^/]+/(\d+)$", model_uri)
    return m.group(1) if m else None


def input_summary(points: pd.DataFrame) -> dict:
    """Tóm tắt input của một user (bảng điểm đã sort theo `ts_utc`, không rỗng)."""
    ts = points.ts_utc.to_numpy()
    dt = np.diff(ts) / np.timedelta64(1, "s")
    local = points.ts_local.to_numpy()
    hour = local.astype("datetime64[h]").astype(np.int64) % 24
    night = (hour >= NIGHT_HOURS[0]) | (hour < NIGHT_HOURS[1])
    lat, lon = points.lat.to_numpy(), points.lon.to_numpy()
    d = _haversine(lat, lon, np.median(lat), np.median(lon))
    return {
        "nPoints": len(points),
        # pd.unique dùng bảng băm, nhanh hơn Series.dt.normalize().nunique() ~3 lần với 2 triệu điểm
        "nDays": len(pd.unique(local.astype("datetime64[D]").astype(np.int64))),
        "medianDtS": round(float(np.median(dt)), 3) if len(dt) else None,
        "nightFrac": round(float(night.mean()), 4),
        "rogKm": round(float(np.sqrt(np.mean(d ** 2))) / 1000, 3),
    }


def _haversine(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = (np.radians(np.asarray(x, dtype=np.float64)) for x in (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_R * np.arcsin(np.sqrt(a))


class Timer:
    """Thời gian (ms) của từng phần một lần dự đoán: `lap(name)` ghi thời gian từ mốc trước tới giờ."""

    def __init__(self):
        self.t0 = self._last = time.perf_counter()
        self.marks: dict[str, float] = {}

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.marks[name] = round((now - self._last) * 1000, 1)
        self._last = now

    def total_ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)


# Metric tách từ dòng log; trường không có trong dòng (vd. confidence khi abstain) thì CloudWatch bỏ qua.
_METRICS = [("RequestMs", "Milliseconds"), ("S3ReadMs", "Milliseconds"), ("InferenceMs", "Milliseconds"),
            ("SummaryMs", "Milliseconds"), ("NPoints", "Count"), ("ColdStart", "Count"),
            ("HomeAbstain", "Count"), ("OfficeAbstain", "Count"),
            ("HomeConfidence", "None"), ("OfficeConfidence", "None")]


class Monitor:
    """Ghi dòng log dự đoán của một function chạy một model."""

    def __init__(self, function: str, model_uri: str):
        self.function = function
        self.model_version = registry_version(model_uri) or "unknown"

    def record(self, *, source: str, user_id: int, result: dict, summary: dict, timer: Timer) -> dict:
        """Ghi một dòng log `prediction`; trả các trường đã ghi (dùng trong test)."""
        home, office = result["home"], result["office"]
        inv = invocation.get()
        fields = {
            "event": "prediction",
            "source": source,                             # sync | read_miss | job | precompute
            "userId": user_id,
            "Function": self.function,
            "ModelVersion": self.model_version,
            "algorithm": result["model"]["name"],
            "algorithmVersion": result["model"]["version"],
            "lambdaVersion": inv.get("lambdaVersion"),
            **{f"input{k[0].upper()}{k[1:]}": v for k, v in summary.items()},
            "homeAbstainReason": home.get("abstain_reason"),
            "officeAbstainReason": office.get("abstain_reason"),
            "RequestMs": timer.total_ms(),
            "checkMs": timer.marks.get("check"),          # kiểm tham số và user tồn tại (một lần đọc S3 nhỏ)
            "S3ReadMs": timer.marks.get("s3Read"),
            "InferenceMs": timer.marks.get("inference"),
            "SummaryMs": timer.marks.get("summary"),
            "NPoints": summary["nPoints"],
            "ColdStart": int(bool(inv.get("coldStart"))),
            "HomeAbstain": int("abstain_reason" in home),
            "OfficeAbstain": int("abstain_reason" in office),
        }
        if "confidence" in home:
            fields["HomeConfidence"] = home["confidence"]
        if "confidence" in office:
            fields["OfficeConfidence"] = office["confidence"]
        fields["_aws"] = {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": NAMESPACE,
                "Dimensions": [["Function", "ModelVersion"]],
                "Metrics": [{"Name": n, "Unit": u} for n, u in _METRICS if fields.get(n) is not None],
            }],
        }
        log.info("prediction user %s model v%s: %.0f ms", user_id, self.model_version, fields["RequestMs"],
                 extra=fields)
        return fields
