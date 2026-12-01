"""Worker của job dự đoán: nhận record SQS, chạy model như endpoint sync, ghi kết quả vào bảng job.

Event source mapping của Lambda đọc hàng đợi và gọi worker với một batch record (batch 1 trên AWS). Worker trả
`{"batchItemFailures": [{"itemIdentifier": <messageId>}]}` cho các record cần giao lại; record không có trong danh
sách thì Lambda xoá khỏi hàng đợi. Hàm cần bật `ReportBatchItemFailures` trên event source mapping.

Mỗi record:

1. `claim` job (`geolife_api.jobs.store`). Không claim được (message trùng, job đã xong, job không tồn tại): bỏ qua và xoá
   message, model không chạy.
2. Chạy `predict_user`.
3. Kết quả:

   | Trường hợp | Job | Message |
   | --- | --- | --- |
   | Thành công | `succeeded` + `result` | xoá |
   | Lỗi của input (`ApiError` 4xx, vd. `no_points`) | `failed` + `error`; chạy lại cũng ra lỗi đó | xoá |
   | Lỗi tạm thời, còn lần nhận | về `queued` | hiện lại sau `retry_delay_s × số lần đã nhận` |
   | Lỗi tạm thời ở lần nhận cuối (`max_receives`) | `failed` + `error` | hiện lại ngay; SQS chuyển vào DLQ |

   Lỗi tạm thời: không nạp được model, không đọc được dữ liệu (`data_unavailable`), exception không lường trước.

Worker bị dừng giữa chừng (timeout, hết RAM) thì không ghi được gì: job ở `running`, message hiện lại sau visibility
timeout của hàng đợi, và lần nhận sau claim lại job vì `running` đã quá `stale_s`.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from . import store as jobs_lib
from ..app.errors import ApiError
from ..app.model import LoadedModel
from ..monitoring.prediction_log import Monitor
from ..app.service import PointStore, predict_user

log = logging.getLogger(__name__)


@dataclass
class WorkerConfig:
    max_receives: int = 3       # bằng maxReceiveCount của hàng đợi
    retry_delay_s: float = 30.0
    stale_s: float = 150.0


class Worker:
    def __init__(self, store: PointStore, jobs: jobs_lib.JobStore, queue: jobs_lib.JobQueue,
                 get_model: Callable[[], LoadedModel], config: WorkerConfig | None = None,
                 monitor: Monitor | None = None):
        """`get_model` trả model đang serve, raise nếu chưa nạp được (lỗi tạm thời). `monitor`: ghi log dự đoán."""
        self.store, self.jobs, self.queue, self.get_model = store, jobs, queue, get_model
        self.config = config or WorkerConfig()
        self.monitor = monitor

    def handle(self, event: dict) -> dict:
        failures = [{"itemIdentifier": r["messageId"]} for r in event.get("Records", []) if not self.process(r)]
        return {"batchItemFailures": failures}

    def process(self, record: dict) -> bool:
        """True: xong với message này (xoá). False: giao lại."""
        receives = int(record["attributes"]["ApproximateReceiveCount"])
        try:
            job_id = json.loads(record["body"])["job_id"]
        except (ValueError, KeyError, TypeError):
            # message không phải do API gửi; để nó đi hết số lần nhận rồi vào DLQ để xem lại
            log.error("message %s has no job_id: %r", record["messageId"], record["body"][:200])
            self._retry(record, 0)
            return False
        try:
            return self._run(job_id, record, receives)
        except jobs_lib.JobsUnavailable:
            # không đọc / ghi được bảng job: chưa biết trạng thái, để message hiện lại sau visibility timeout
            log.exception("job store unavailable while processing job %s", job_id)
            return False

    def _run(self, job_id: str, record: dict, receives: int) -> bool:
        started = datetime.now(UTC)
        job = self.jobs.claim(job_id, started, self.config.stale_s)
        if job is None:
            log.info("job %s skipped: not claimable (duplicate message or already done)", job_id,
                     extra={"jobId": job_id, "receiveCount": receives})
            return True
        attempt = job["attempts"]
        ctx = {"jobId": job_id, "userId": job["user_id"], "attempt": attempt, "receiveCount": receives,
               "queueWaitMs": _ms(jobs_lib.parse_iso_ms(job["created_at"]), started)}

        try:
            model = self.get_model()
        except Exception:
            log.exception("job %s: model unavailable", job_id, extra=ctx)
            return self._transient(job_id, attempt, started, record, receives, ctx,
                                   {"code": "model_unavailable", "message": "model could not be loaded"})
        try:
            result = predict_user(self.store, model, job["user_id"], job.get("start"), job.get("end"),
                                  monitor=self.monitor, source="job")
        except ApiError as e:
            error = {"code": e.code, "message": e.message}
            if e.status < 500:
                self._finish(job_id, attempt, started, ctx, error=error)
                return True
            return self._transient(job_id, attempt, started, record, receives, ctx, error)
        except Exception:
            log.exception("job %s: unexpected error", job_id, extra=ctx)
            return self._transient(job_id, attempt, started, record, receives, ctx,
                                   {"code": "internal_error", "message": "unexpected error"})
        self._finish(job_id, attempt, started, ctx, result=result)
        return True

    def _finish(self, job_id: str, attempt: int, started: datetime, ctx: dict, *, result: dict | None = None,
                error: dict | None = None) -> None:
        finished = datetime.now(UTC)
        if not self.jobs.finish(job_id, attempt, finished, result=result, error=error):
            # một lần claim sau đã nhận job (lần này bị coi là dừng); kết quả của lần đó được giữ
            log.warning("job %s attempt %s finished but lost its claim", job_id, attempt, extra=ctx)
            return
        status = "succeeded" if result is not None else "failed"
        log.info("job %s %s", job_id, status,
                 extra={**ctx, "status": status, "processMs": _ms(started, finished),
                        **({"errorCode": error["code"]} if error else {})})

    def _transient(self, job_id: str, attempt: int, started: datetime, record: dict, receives: int, ctx: dict,
                   error: dict) -> bool:
        if receives >= self.config.max_receives:
            log.error("job %s failed after %s receives: %s", job_id, receives, error["code"], extra=ctx)
            self._finish(job_id, attempt, started, ctx, error=error)
            self._retry(record, 0)
        else:
            delay = self.config.retry_delay_s * receives
            log.warning("job %s attempt %s: %s, retrying in %.0fs", job_id, attempt, error["code"], delay, extra=ctx)
            self.jobs.requeue(job_id, attempt)
            self._retry(record, delay)
        return False

    def _retry(self, record: dict, delay_s: float) -> None:
        try:
            self.queue.retry_later(record["receiptHandle"], delay_s)
        except jobs_lib.JobsUnavailable:
            # message vẫn hiện lại, chỉ là sau visibility timeout thay vì sau delay_s
            log.exception("cannot change visibility of message %s", record["messageId"])


def _ms(a: datetime, b: datetime) -> int:
    return round((b - a).total_seconds() * 1000)
