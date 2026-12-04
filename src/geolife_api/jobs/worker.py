"""Worker của job dự đoán: nhận record SQS, chạy model như endpoint sync, ghi tiến độ và kết quả vào bảng job.

Event source mapping của Lambda đọc hàng đợi và gọi worker với một batch record (batch 1 trên AWS). Worker trả
`{"batchItemFailures": [{"itemIdentifier": <messageId>}]}` cho các record cần giao lại; record không có trong danh
sách thì Lambda xoá khỏi hàng đợi. Hàm cần bật `ReportBatchItemFailures` trên event source mapping.

Mỗi worker chạy một model version. Canary chia job ở tầng Lambda: event source mapping gọi alias `live` của function
worker, alias chia `canary_weight` % lần gọi sang Lambda version chứa model của challenger. Model của job vì vậy được
chọn lúc worker nhận message, theo alias tại thời điểm đó, không theo lúc gửi job.

Mỗi record:

1. Lần nhận thứ `max_receives + 1` (hàng đợi đặt `maxReceiveCount = max_receives + 1`): các lần trước không ghi được
   kết quả, tức worker bị dừng giữa chừng (timeout, hết RAM). Không chạy model; ghi job `failed` với
   `worker_crashed` và bước cuối cùng đã ghi, rồi trả message để lần nhận sau SQS chuyển vào DLQ.
2. `claim` job (`geolife_api.jobs.store`), đặt `stage = waiting_model` và `model_version` của worker. Không claim được
   (message trùng, job đã xong, job không tồn tại): bỏ qua và xoá message, model không chạy.
3. Chờ model, rồi chạy `predict_user`; mỗi bước ghi `stage` vào bảng (`reading_points`, `predicting`).
4. Kết quả:

   | Trường hợp | Job | Message |
   | --- | --- | --- |
   | Thành công | `succeeded` + `result` | xoá |
   | Lỗi của input (`ApiError` 4xx, vd. `no_points`) | `failed` + `error`; chạy lại cũng ra lỗi đó | xoá |
   | Lỗi tạm thời, còn lần nhận | về `queued` + `error` + `next_retry_at` | hiện lại sau `retry_delay_s × số lần đã nhận` |
   | Lỗi tạm thời ở lần nhận thứ `max_receives` | `failed` + `error` | hiện lại ngay; lần nhận sau là bước 1, rồi DLQ |

   Lỗi tạm thời: không nạp được model, không đọc được dữ liệu (`data_unavailable`), exception không lường trước.
   `error.stage` là bước đang chạy khi lỗi.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import store as jobs_lib
from ..app.errors import ApiError
from ..app.model import LoadedModel
from ..monitoring.prediction_log import Monitor
from ..app.service import PointStore, predict_user

log = logging.getLogger(__name__)


@dataclass
class WorkerConfig:
    max_receives: int = 3       # số lần chạy tối đa; maxReceiveCount của hàng đợi là max_receives + 1
    retry_delay_s: float = 30.0
    stale_s: float = 150.0


class _LostClaim(Exception):
    """Một lần claim sau đã nhận job (lần chạy này bị coi là đã dừng)."""


class Worker:
    def __init__(self, store: PointStore, jobs: jobs_lib.JobStore, queue: jobs_lib.JobQueue,
                 get_model: Callable[[], LoadedModel], config: WorkerConfig | None = None,
                 monitor: Monitor | None = None, model_version: int | None = None):
        """`get_model` trả model đang serve, raise nếu chưa nạp được (lỗi tạm thời). `monitor`: ghi log dự đoán.
        `model_version`: registry version của model, ghi vào job khi claim."""
        self.store, self.jobs, self.queue, self.get_model = store, jobs, queue, get_model
        self.config = config or WorkerConfig()
        self.monitor = monitor
        self.model_version = model_version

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
            if receives > self.config.max_receives:
                return self._abandon(job_id, record, receives)
            return self._run(job_id, record, receives)
        except jobs_lib.JobsUnavailable:
            # không đọc / ghi được bảng job: chưa biết trạng thái, để message hiện lại sau visibility timeout
            log.exception("job store unavailable while processing job %s", job_id)
            return False

    def _abandon(self, job_id: str, record: dict, receives: int) -> bool:
        job = self.jobs.fail_abandoned(job_id, datetime.now(UTC), self.config.stale_s,
                                       f"no attempt finished after {receives - 1} receives "
                                       "(worker stopped by timeout or out of memory)")
        if job is not None:
            log.error("job %s failed: worker stopped during stage %s", job_id, job["error"].get("stage"),
                      extra={"jobId": job_id, "receiveCount": receives, "status": "failed",
                             "errorCode": "worker_crashed", "stage": job["error"].get("stage")})
        # job đã xong ở lần nhận cuối (lỗi tạm thời) hoặc vừa được đánh dấu: message vào DLQ để xem lại
        self._retry(record, 0)
        return False

    def _run(self, job_id: str, record: dict, receives: int) -> bool:
        started = datetime.now(UTC)
        job = self.jobs.claim(job_id, started, self.config.stale_s, self.model_version)
        if job is None:
            log.info("job %s skipped: not claimable (duplicate message or already done)", job_id,
                     extra={"jobId": job_id, "receiveCount": receives})
            return True
        attempt = job["attempts"]
        ctx = {"jobId": job_id, "userId": job["user_id"], "attempt": attempt, "receiveCount": receives,
               "modelVersion": self.model_version,
               "queueWaitMs": _ms(jobs_lib.parse_iso_ms(job["created_at"]), started)}
        stage = [job["stage"]]   # bước đang chạy, để ghi vào error khi lỗi

        def on_stage(name: str) -> None:
            stage[0] = name
            try:
                ok = self.jobs.set_stage(job_id, attempt, name, datetime.now(UTC))
            except jobs_lib.JobsUnavailable:
                # tiến độ không ghi được thì job vẫn chạy tiếp; kết quả ghi ở finish
                log.warning("job %s: cannot record stage %s", job_id, name, extra=ctx, exc_info=True)
                return
            if not ok:
                raise _LostClaim

        try:
            try:
                model = self.get_model()
            except Exception:
                log.exception("job %s: model unavailable", job_id, extra=ctx)
                return self._transient(job_id, attempt, started, record, receives, ctx,
                                       {"code": "model_unavailable", "message": "model could not be loaded",
                                        "stage": stage[0]})
            try:
                result = predict_user(self.store, model, job["user_id"], job.get("start"), job.get("end"),
                                      monitor=self.monitor, source="job", on_stage=on_stage)
            except ApiError as e:
                error = {"code": e.code, "message": e.message, "stage": stage[0]}
                if e.status < 500:
                    self._finish(job_id, attempt, started, ctx, error=error)
                    return True
                return self._transient(job_id, attempt, started, record, receives, ctx, error)
            except _LostClaim:
                raise
            except Exception:
                log.exception("job %s: unexpected error", job_id, extra=ctx)
                return self._transient(job_id, attempt, started, record, receives, ctx,
                                       {"code": "internal_error", "message": "unexpected error", "stage": stage[0]})
        except _LostClaim:
            log.warning("job %s attempt %s lost its claim, stopping", job_id, attempt, extra=ctx)
            return True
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
                        **({"errorCode": error["code"], "stage": error["stage"]} if error else {})})

    def _transient(self, job_id: str, attempt: int, started: datetime, record: dict, receives: int, ctx: dict,
                   error: dict) -> bool:
        if receives >= self.config.max_receives:
            log.error("job %s failed after %s receives: %s at %s", job_id, receives, error["code"], error["stage"],
                      extra=ctx)
            self._finish(job_id, attempt, started, ctx, error=error)
            self._retry(record, 0)
        else:
            delay = self.config.retry_delay_s * receives
            log.warning("job %s attempt %s: %s at %s, retrying in %.0fs", job_id, attempt, error["code"],
                        error["stage"], delay, extra={**ctx, "errorCode": error["code"], "stage": error["stage"]})
            self.jobs.requeue(job_id, attempt, error, datetime.now(UTC) + timedelta(seconds=delay))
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
