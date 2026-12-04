"""Nhánh tính sẵn của function worker: một message là một user, chạy model như endpoint sync rồi ghi vào bảng kết quả.

Event source mapping của hàng đợi `geolife-precompute` gọi alias `live` của worker, alias đã chia `canary_weight` %
số lần gọi sang Lambda version chứa model của challenger. Mỗi message là một lần gọi, nên model của từng user được
chọn lúc worker nhận message.

Khác với job của client, message tính sẵn không có trạng thái mà client theo dõi: không claim, không ghi tiến độ. Message
trùng (SQS giao ít nhất một lần) chỉ làm một user được tính và ghi lại với cùng kết quả.

| Trường hợp | Bảng | Message |
| --- | --- | --- |
| Thành công | ghi item `source = "precompute"` | xoá |
| Lỗi của input (`ApiError` 4xx, vd. `no_points`): chạy lại cũng ra lỗi đó | không ghi | xoá |
| Lỗi tạm thời, còn lần nhận | không ghi | hiện lại sau `retry_delay_s × số lần đã nhận` |
| Lỗi tạm thời ở lần nhận thứ `max_receives`, hoặc message sai dạng | không ghi | hiện lại ngay; hàng đợi đặt `maxReceiveCount = max_receives` nên lần nhận sau SQS chuyển vào DLQ |

Lỗi tạm thời: không nạp được model, không đọc được điểm (`data_unavailable`), không ghi được bảng, exception không
lường trước. Item cũ của user (nếu có) giữ nguyên khi lần chạy lỗi.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from ..app.errors import ApiError
from ..app.model import LoadedModel
from ..app.service import PointStore, predict_user
from ..monitoring.prediction_log import Monitor
from .queue import PrecomputeMessage, QueueUnavailable, SqsPrecomputeQueue
from .store import PredictionRecorder, PredictionsUnavailable

log = logging.getLogger(__name__)


@dataclass
class PrecomputeConfig:
    max_receives: int = 3        # số lần chạy tối đa; bằng maxReceiveCount của hàng đợi
    retry_delay_s: float = 30.0  # lần thử thứ n sau lỗi tạm thời chờ n × chừng này giây


class PrecomputeWorker:
    def __init__(self, store: PointStore, recorder: PredictionRecorder, queue: SqsPrecomputeQueue,
                 get_model: Callable[[], LoadedModel], config: PrecomputeConfig | None = None,
                 monitor: Monitor | None = None):
        """`get_model` trả model đang serve, raise nếu chưa nạp được (lỗi tạm thời)."""
        self.store, self.recorder, self.queue, self.get_model = store, recorder, queue, get_model
        self.config = config or PrecomputeConfig()
        self.monitor = monitor

    def process(self, record: dict) -> bool:
        """True: xong với message này (xoá). False: giao lại."""
        receives = int(record["attributes"]["ApproximateReceiveCount"])
        try:
            msg = PrecomputeMessage.parse(record["body"])
        except ValueError:
            log.exception("message %s is not a valid precompute message", record["messageId"])
            self._retry(record, 0)
            return False
        ctx = {"event": "precompute", "runId": msg.run_id, "userId": msg.user_id, "receiveCount": receives,
               "modelVersion": self.recorder.model_version}
        t0 = time.perf_counter()
        try:
            result = predict_user(self.store, self.get_model(), msg.user_id, monitor=self.monitor,
                                  source="precompute")
            self.recorder.record(result, source="precompute", now=datetime.now(UTC), run_id=msg.run_id)
        except ApiError as e:
            if e.status < 500:
                log.warning("precompute user %s skipped: %s", msg.user_id, e.code,
                            extra={**ctx, "status": "skipped", "errorCode": e.code})
                return True
            return self._transient(record, receives, ctx, e.code)
        except PredictionsUnavailable:
            log.exception("precompute user %s: cannot write the result", msg.user_id, extra=ctx)
            return self._transient(record, receives, ctx, "predictions_unavailable")
        except Exception:
            # model chưa nạp được hoặc lỗi không lường trước; traceback nằm trong log
            log.exception("precompute user %s: unexpected error", msg.user_id, extra=ctx)
            return self._transient(record, receives, ctx, "internal_error")
        log.info("precompute user %s succeeded", msg.user_id,
                 extra={**ctx, "status": "succeeded", "processMs": round((time.perf_counter() - t0) * 1000)})
        return True

    def _transient(self, record: dict, receives: int, ctx: dict, code: str) -> bool:
        if receives >= self.config.max_receives:
            log.error("precompute user %s failed after %s receives: %s", ctx["userId"], receives, code,
                      extra={**ctx, "status": "failed", "errorCode": code})
            self._retry(record, 0)
        else:
            delay = self.config.retry_delay_s * receives
            log.warning("precompute user %s: %s, retrying in %.0fs", ctx["userId"], code, delay,
                        extra={**ctx, "status": "retrying", "errorCode": code})
            self._retry(record, delay)
        return False

    def _retry(self, record: dict, delay_s: float) -> None:
        try:
            self.queue.retry_later(record["receiptHandle"], delay_s)
        except QueueUnavailable:
            # message vẫn hiện lại, chỉ là sau visibility timeout thay vì sau delay_s
            log.exception("cannot change visibility of message %s", record["messageId"])
