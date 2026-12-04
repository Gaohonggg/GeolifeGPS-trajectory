"""Job dự đoán bất đồng bộ: trạng thái job trong DynamoDB, hàng đợi SQS.

API nhận job (`POST /v1/users/{id}/prediction-jobs`): ghi job `queued` vào bảng rồi gửi message `{"job_id"}` lên
hàng đợi. Worker (`geolife_api.jobs.worker`) nhận message, chạy model, ghi kết quả vào bảng. Client đọc job bằng
`GET /v1/jobs/{id}`.

Trạng thái và điều kiện ghi:

    queued ──claim──▶ running ──finish──▶ succeeded | failed
      ▲                  │
      └─────requeue──────┘   lỗi tạm thời, còn lần thử
    queued | running ──fail_abandoned──▶ failed   message đã nhận quá số lần thử (worker bị dừng giữa chừng)

- `claim`: chỉ khi job đang `queued`, hoặc `running` đã quá `stale_s` giây (worker trước bị dừng giữa chừng, không
  kịp ghi). SQS giao message ít nhất một lần, nên cùng một job có thể đến worker hai lần; lần thứ hai không thoả điều
  kiện và model không chạy lại.
- `finish`, `requeue`, `set_stage`: chỉ khi job vẫn `running` với đúng `attempts` của lần claim, để một worker đã bị
  coi là dừng không ghi đè kết quả của lần chạy sau.

Tiến độ của lần chạy: `stage` là bước đang chạy (`STAGES`), `stage_started_at` là lúc bắt đầu bước đó. `claim` đặt bước
đầu tiên và `model_version` (registry version mà worker nhận job đang chạy) trong cùng lần ghi. Lỗi ghi kèm bước xảy ra
lỗi (`error.stage`). Job về `queued` sau lỗi tạm thời giữ `error` của lần vừa lỗi và `next_retry_at` (lúc lần thử sau
được giao); `claim` của lần sau xoá cả hai.

Kết quả và lỗi lưu dạng chuỗi JSON: kiểu Number của DynamoDB đọc ra thành `Decimal`, còn chuỗi JSON giữ nguyên số
thực như response của endpoint sync.
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Protocol

import boto3
from botocore.exceptions import BotoCoreError, ClientError

STAGES = ("waiting_model", "reading_points", "predicting")


class JobsUnavailable(Exception):
    """Không ghi / đọc được bảng job hoặc hàng đợi."""


def iso_ms(t: datetime) -> str:
    """`2026-11-27T03:00:00.123Z`; độ dài cố định nên so sánh chuỗi đúng thứ tự thời gian."""
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def parse_iso_ms(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def new_job(user_id: int, start: str | None, end: str | None, now: datetime, ttl_days: float) -> dict:
    """Job `queued`; `expires_at` (epoch giây) là cột TTL: DynamoDB tự xoá item sau thời điểm này."""
    job = {"job_id": str(uuid.uuid4()), "status": "queued", "user_id": user_id, "created_at": iso_ms(now),
           "attempts": 0, "expires_at": int(now.timestamp() + ttl_days * 86400)}
    if start is not None:
        job["start"] = start
    if end is not None:
        job["end"] = end
    return job


def view(job: dict) -> dict:
    """Body của job trong response (schema `Job` của docs/openapi.yaml)."""
    return {k: v for k, v in job.items() if k != "expires_at"}


class JobStore(Protocol):
    """Bảng job. Lỗi khi đọc / ghi báo bằng `JobsUnavailable`; điều kiện ghi không thoả thì trả None / False."""

    def create(self, job: dict) -> None: ...

    def get(self, job_id: str) -> dict | None: ...

    def claim(self, job_id: str, now: datetime, stale_s: float, model_version: int | None = None) -> dict | None:
        """Chuyển sang `running`, tăng `attempts`, `stage` về bước đầu, ghi `model_version` nếu có; trả job sau khi
        ghi, None nếu job không ở trạng thái nhận được."""

    def set_stage(self, job_id: str, attempt: int, stage: str, now: datetime) -> bool:
        """Ghi bước đang chạy của lần claim `attempt`."""

    def finish(self, job_id: str, attempt: int, now: datetime, *, result: dict | None = None,
               error: dict | None = None) -> bool:
        """`succeeded` kèm `result`, hoặc `failed` kèm `error`."""

    def requeue(self, job_id: str, attempt: int, error: dict, next_retry_at: datetime) -> bool:
        """Về `queued` để lần giao message sau claim lại được; giữ lỗi của lần này và lúc thử lại."""

    def fail_abandoned(self, job_id: str, now: datetime, stale_s: float, message: str) -> dict | None:
        """`failed` với `worker_crashed` khi job còn `queued`, hoặc `running` đã quá `stale_s` giây; `error.stage` là
        bước cuối cùng đã ghi. Trả job sau khi ghi, None nếu job đã xong, đang chạy hoặc không tồn tại."""

    def fail_queued(self, job_id: str, now: datetime, error: dict) -> bool:
        """`queued` → `failed`, khi API ghi được job nhưng không gửi được message."""


class JobQueue(Protocol):
    def send(self, job_id: str) -> None: ...

    def retry_later(self, receipt_handle: str, delay_s: float) -> None:
        """Message hiện lại trên hàng đợi sau `delay_s` giây thay vì sau cả visibility timeout."""


# ---- DynamoDB ----

_STR = ("job_id", "status", "start", "end", "created_at", "started_at", "finished_at", "stage", "stage_started_at",
        "next_retry_at")
_NUM = ("user_id", "attempts", "expires_at", "model_version")
_JSON = ("result", "error")
_NAMES = {"#s": "status", "#a": "attempts", "#t0": "started_at", "#t1": "finished_at", "#r": "result", "#e": "error",
          "#g": "stage", "#gt": "stage_started_at", "#n": "next_retry_at", "#m": "model_version"}


def _to_item(job: dict) -> dict:
    item = {}
    for k, v in job.items():
        if k in _STR:
            item[k] = {"S": v}
        elif k in _NUM:
            item[k] = {"N": str(v)}
        elif k in _JSON:
            item[k] = {"S": json.dumps(v)}
        else:
            raise KeyError(k)
    return item


def _from_item(item: dict) -> dict:
    job = {}
    for k, v in item.items():
        if k in _NUM:
            job[k] = int(v["N"])
        elif k in _JSON:
            job[k] = json.loads(v["S"])
        else:
            job[k] = v["S"]
    return job


class DynamoJobStore:
    """Bảng có khoá chính `job_id` (chuỗi), cột TTL `expires_at`."""

    def __init__(self, table: str, client=None):
        self.table = table
        self.db = client or boto3.client("dynamodb")

    def _call(self, op: str, **kw) -> dict | None:
        """Gọi DynamoDB; None khi điều kiện ghi không thoả."""
        try:
            return getattr(self.db, op)(TableName=self.table, **kw)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise JobsUnavailable(f"{op} on {self.table}: {e}") from e
        except BotoCoreError as e:
            raise JobsUnavailable(f"{op} on {self.table}: {e}") from e

    def create(self, job: dict) -> None:
        self._call("put_item", Item=_to_item(job), ConditionExpression="attribute_not_exists(job_id)")

    def get(self, job_id: str) -> dict | None:
        r = self._call("get_item", Key={"job_id": {"S": job_id}}, ConsistentRead=True)
        return _from_item(r["Item"]) if r and "Item" in r else None

    def claim(self, job_id: str, now: datetime, stale_s: float, model_version: int | None = None) -> dict | None:
        sets = "#s = :running, #t0 = :now, #a = #a + :one, #g = :stage, #gt = :now"
        names = ["#s", "#t0", "#a", "#g", "#gt", "#e", "#n"]
        values = {
            ":running": {"S": "running"}, ":queued": {"S": "queued"}, ":one": {"N": "1"},
            ":now": {"S": iso_ms(now)}, ":stale": {"S": iso_ms(now - timedelta(seconds=stale_s))},
            ":stage": {"S": STAGES[0]},
        }
        if model_version is not None:
            sets += ", #m = :model"
            names.append("#m")
            values[":model"] = {"N": str(model_version)}
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression=f"SET {sets} REMOVE #e, #n",
            ConditionExpression="#s = :queued OR (#s = :running AND #t0 < :stale)",
            ExpressionAttributeNames={k: _NAMES[k] for k in names},
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW")
        return _from_item(r["Attributes"]) if r else None

    def set_stage(self, job_id: str, attempt: int, stage: str, now: datetime) -> bool:
        if stage not in STAGES:
            raise ValueError(stage)
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #g = :stage, #gt = :now",
            ConditionExpression="#s = :running AND #a = :attempt",
            ExpressionAttributeNames={k: _NAMES[k] for k in ("#g", "#gt", "#s", "#a")},
            ExpressionAttributeValues={":stage": {"S": stage}, ":now": {"S": iso_ms(now)},
                                       ":running": {"S": "running"}, ":attempt": {"N": str(attempt)}})
        return r is not None

    def finish(self, job_id: str, attempt: int, now: datetime, *, result: dict | None = None,
               error: dict | None = None) -> bool:
        if (result is None) == (error is None):
            raise ValueError("finish needs exactly one of result, error")
        status, field, value = ("succeeded", "#r", result) if result is not None else ("failed", "#e", error)
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression=f"SET #s = :status, #t1 = :now, {field} = :value REMOVE #g, #gt, #n",
            ConditionExpression="#s = :running AND #a = :attempt",
            ExpressionAttributeNames={k: _NAMES[k] for k in ("#s", "#t1", "#a", field, "#g", "#gt", "#n")},
            ExpressionAttributeValues={":status": {"S": status}, ":now": {"S": iso_ms(now)},
                                       ":value": {"S": json.dumps(value)}, ":running": {"S": "running"},
                                       ":attempt": {"N": str(attempt)}})
        return r is not None

    def requeue(self, job_id: str, attempt: int, error: dict, next_retry_at: datetime) -> bool:
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #s = :queued, #e = :error, #n = :retry REMOVE #g, #gt",
            ConditionExpression="#s = :running AND #a = :attempt",
            ExpressionAttributeNames={k: _NAMES[k] for k in ("#s", "#a", "#e", "#n", "#g", "#gt")},
            ExpressionAttributeValues={":queued": {"S": "queued"}, ":running": {"S": "running"},
                                       ":attempt": {"N": str(attempt)}, ":error": {"S": json.dumps(error)},
                                       ":retry": {"S": iso_ms(next_retry_at)}})
        return r is not None

    def fail_abandoned(self, job_id: str, now: datetime, stale_s: float, message: str) -> dict | None:
        job = self.get(job_id)
        if job is None or job["status"] not in ("queued", "running"):
            return None
        error = {"code": "worker_crashed", "message": message, **({"stage": job["stage"]} if "stage" in job else {})}
        # điều kiện gồm attempts đã đọc: một lần claim xen giữa lúc đọc và lúc ghi thì không ghi đè
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #s = :failed, #t1 = :now, #e = :error REMOVE #g, #gt, #n",
            ConditionExpression="#a = :attempt AND (#s = :queued OR (#s = :running AND #t0 < :stale))",
            ExpressionAttributeNames={k: _NAMES[k] for k in ("#s", "#t1", "#e", "#g", "#gt", "#n", "#a", "#t0")},
            ExpressionAttributeValues={":failed": {"S": "failed"}, ":now": {"S": iso_ms(now)},
                                       ":error": {"S": json.dumps(error)}, ":queued": {"S": "queued"},
                                       ":running": {"S": "running"}, ":attempt": {"N": str(job["attempts"])},
                                       ":stale": {"S": iso_ms(now - timedelta(seconds=stale_s))}},
            ReturnValues="ALL_NEW")
        return _from_item(r["Attributes"]) if r else None

    def fail_queued(self, job_id: str, now: datetime, error: dict) -> bool:
        r = self._call(
            "update_item", Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #s = :failed, #t1 = :now, #e = :error",
            ConditionExpression="#s = :queued",
            ExpressionAttributeNames={k: _NAMES[k] for k in ("#s", "#t1", "#e")},
            ExpressionAttributeValues={":failed": {"S": "failed"}, ":now": {"S": iso_ms(now)},
                                       ":error": {"S": json.dumps(error)}, ":queued": {"S": "queued"}})
        return r is not None


# ---- SQS ----

class SqsJobQueue:
    def __init__(self, url: str, client=None):
        self.url = url
        self.sqs = client or boto3.client("sqs")

    def _call(self, op: str, **kw) -> None:
        try:
            getattr(self.sqs, op)(QueueUrl=self.url, **kw)
        except (BotoCoreError, ClientError) as e:
            raise JobsUnavailable(f"{op} on {self.url}: {e}") from e

    def send(self, job_id: str) -> None:
        self._call("send_message", MessageBody=json.dumps({"job_id": job_id}))

    def retry_later(self, receipt_handle: str, delay_s: float) -> None:
        self._call("change_message_visibility", ReceiptHandle=receipt_handle, VisibilityTimeout=int(delay_s))


def from_settings(table: str | None, queue_url: str | None) -> tuple[JobStore | None, JobQueue | None]:
    """Cả hai cùng có thì dựng bảng và hàng đợi; thiếu một thì endpoint job trả 503 `jobs_unavailable`."""
    if not (table and queue_url):
        return None, None
    return DynamoJobStore(table), SqsJobQueue(queue_url)
