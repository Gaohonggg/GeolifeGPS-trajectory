"""Job bất đồng bộ với DynamoDB và SQS giả (moto): endpoint gửi / đọc job, worker, thử lại và DLQ."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from geolife_api.jobs import store as jobs_lib
from geolife_api import lambda_handlers
from geolife_api.jobs.store import DynamoJobStore, SqsJobQueue
from geolife_api.app.main import State, create_app
from geolife_api.app.service import DataUnavailable
from geolife_api.jobs.worker import Worker, WorkerConfig

from .test_lambda_handler import fake_loads, lambda_env  # noqa: F401  (fixture)
from .test_routes import PLACE, FakeModel, FakeStore, points

REGION = "ap-southeast-1"
MAX_RECEIVES = 3
RESULT = {"home": PLACE, "office": {"abstain_reason": "insufficient_workdays"}}


class Aws:
    """Bảng job, hàng đợi và DLQ giống stack app (maxReceiveCount = 3)."""

    def __init__(self):
        self.db = boto3.client("dynamodb", region_name=REGION)
        self.sqs = boto3.client("sqs", region_name=REGION)
        self.db.create_table(TableName="jobs", BillingMode="PAY_PER_REQUEST",
                             KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
                             AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}])
        self.dlq_url = self.sqs.create_queue(QueueName="jobs-dlq")["QueueUrl"]
        dlq_arn = self.sqs.get_queue_attributes(QueueUrl=self.dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        self.url = self.sqs.create_queue(QueueName="jobs", Attributes={
            "VisibilityTimeout": "720",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": MAX_RECEIVES}),
        })["QueueUrl"]
        self.arn = self.sqs.get_queue_attributes(QueueUrl=self.url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        self.jobs = DynamoJobStore("jobs", self.db)
        self.queue = SqsJobQueue(self.url, self.sqs)

    def count(self, url: str) -> int:
        attrs = self.sqs.get_queue_attributes(
            QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
        return sum(int(v) for v in attrs["Attributes"].values())

    def n_jobs(self) -> int:
        return self.db.scan(TableName="jobs")["Count"]

    def receive(self) -> dict | None:
        """Event mà event source mapping gửi cho worker (batch 1), hoặc None nếu hàng đợi không có message hiện."""
        r = self.sqs.receive_message(QueueUrl=self.url, MaxNumberOfMessages=1, MessageSystemAttributeNames=["All"])
        if not r.get("Messages"):
            return None
        m = r["Messages"][0]
        return {"Records": [{
            "messageId": m["MessageId"], "receiptHandle": m["ReceiptHandle"], "body": m["Body"],
            "attributes": m["Attributes"], "messageAttributes": {}, "md5OfBody": m["MD5OfBody"],
            "eventSource": "aws:sqs", "eventSourceARN": self.arn, "awsRegion": REGION,
        }]}

    def ack(self, event: dict, response: dict) -> None:
        """Việc event source mapping làm sau khi worker trả: xoá các record không nằm trong batchItemFailures."""
        failed = {f["itemIdentifier"] for f in response["batchItemFailures"]}
        for r in event["Records"]:
            if r["messageId"] not in failed:
                self.sqs.delete_message(QueueUrl=self.url, ReceiptHandle=r["receiptHandle"])


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield Aws()


class CountingModel(FakeModel):
    def __init__(self):
        super().__init__(RESULT)
        self.calls = 0

    def predict(self, pts):
        self.calls += 1
        return super().predict(pts)


class FlakyStore(FakeStore):
    """Đọc điểm lỗi `fail_times` lần đầu."""

    def __init__(self, users, fail_times):
        super().__init__(users)
        self.fail_times = fail_times

    def fetch_points(self, user_id, start=None, end=None):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise DataUnavailable("S3 unavailable")
        return super().fetch_points(user_id, start, end)


def api(aws, store=None, model=None):
    state = State(store or FakeStore({5: points()}), model or FakeModel(RESULT), jobs=aws.jobs, queue=aws.queue)
    return TestClient(create_app(state=state))


def worker(aws, store=None, model=None, get_model=None):
    model = model or CountingModel()
    return Worker(store or FakeStore({5: points()}), aws.jobs, aws.queue, get_model or (lambda: model),
                  WorkerConfig(max_receives=MAX_RECEIVES, retry_delay_s=0, stale_s=150))


def drain(aws, w: Worker, limit: int = 10) -> int:
    """Chạy worker như event source mapping tới khi hàng đợi không còn message hiện; trả số lần gọi worker."""
    for n in range(limit):
        event = aws.receive()
        if event is None:
            return n
        aws.ack(event, w.handle(event))
    raise AssertionError("queue did not drain")


# ---- endpoint ----

def test_submit_queues_job_and_message(aws):
    with api(aws) as c:
        r = c.post("/v1/users/5/prediction-jobs?start=2008-10-23T03:00:00Z")
    assert r.status_code == 202
    body = r.json()
    assert r.headers["location"] == f"/v1/jobs/{body['job_id']}"
    assert body["status"] == "queued" and body["user_id"] == 5 and body["attempts"] == 0
    assert body["start"] == "2008-10-23T03:00:00Z" and "end" not in body and "expires_at" not in body
    item = aws.jobs.get(body["job_id"])
    created = jobs_lib.parse_iso_ms(item["created_at"])
    assert item["expires_at"] == int(created.timestamp() + 7 * 86400)
    assert json.loads(aws.receive()["Records"][0]["body"]) == {"job_id": body["job_id"]}


@pytest.mark.parametrize(("path", "status", "code"), [
    ("/v1/users/999/prediction-jobs", 404, "user_not_found"),
    ("/v1/users/5/prediction-jobs?start=not-a-date", 400, "invalid_request"),
    ("/v1/users/5/prediction-jobs?start=2008-10-24T00:00:00Z&end=2008-10-23T00:00:00Z", 400, "invalid_time_range"),
    ("/v1/users/-1/prediction-jobs", 400, "invalid_request"),
])
def test_submit_rejects_bad_request_without_job(aws, path, status, code):
    with api(aws) as c:
        r = c.post(path)
    assert r.status_code == status and r.json()["error"]["code"] == code
    assert aws.n_jobs() == 0 and aws.count(aws.url) == 0


def test_submit_does_not_need_model():
    """Model chưa nạp xong: endpoint sync trả 503, endpoint job vẫn nhận (worker mới chạy model)."""
    with mock_aws():
        aws = Aws()
        state = State(FakeStore({5: points()}), None, jobs=aws.jobs, queue=aws.queue)
        with TestClient(create_app(state=state)) as c:
            assert c.post("/v1/users/5/predictions").status_code == 503
            assert c.post("/v1/users/5/prediction-jobs").status_code == 202


def test_submit_marks_job_failed_when_queue_is_down(aws):
    class DownQueue:
        def send(self, job_id):
            raise jobs_lib.JobsUnavailable("SQS down")

    state = State(FakeStore({5: points()}), FakeModel(RESULT), jobs=aws.jobs, queue=DownQueue())
    with TestClient(create_app(state=state)) as c:
        r = c.post("/v1/users/5/prediction-jobs")
    assert r.status_code == 503 and r.json()["error"]["code"] == "jobs_unavailable"
    [item] = aws.db.scan(TableName="jobs")["Items"]
    assert item["status"]["S"] == "failed"


def test_get_job(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
        r = c.get(f"/v1/jobs/{job_id}")
        missing = c.get("/v1/jobs/3f6c1b0e-8a3d-4c41-9a51-6f0d2a7e9b12")
        bad = c.get("/v1/jobs/not-a-uuid")
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "job_not_found"
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_request"


def test_jobs_not_configured():
    with TestClient(create_app(state=State(FakeStore({5: points()}), FakeModel(RESULT)))) as c:
        for r in (c.post("/v1/users/5/prediction-jobs"), c.get("/v1/jobs/3f6c1b0e-8a3d-4c41-9a51-6f0d2a7e9b12")):
            assert r.status_code == 503 and r.json()["error"]["code"] == "jobs_unavailable"


# ---- worker ----

def test_job_result_matches_sync_response(aws):
    with api(aws) as c:
        sync = c.post("/v1/users/5/predictions?start=2008-10-23T03:00:00Z").json()
        job_id = c.post("/v1/users/5/prediction-jobs?start=2008-10-23T03:00:00Z").json()["job_id"]
        assert drain(aws, worker(aws)) == 1
        job = c.get(f"/v1/jobs/{job_id}").json()
    assert job["status"] == "succeeded" and job["attempts"] == 1
    assert job["result"] == sync
    assert job["created_at"] <= job["started_at"] <= job["finished_at"]
    assert "error" not in job
    assert aws.count(aws.url) == 0


def test_duplicate_message_runs_model_once(aws):
    model = CountingModel()
    w = worker(aws, model=model)
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    event = aws.receive()
    assert w.handle(event) == {"batchItemFailures": []}
    assert w.handle(event) == {"batchItemFailures": []}   # SQS giao lại cùng message
    aws.queue.send(job_id)                                 # hoặc một message khác mang cùng job_id
    drain(aws, w)
    assert model.calls == 1
    job = aws.jobs.get(job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 1


def test_transient_error_is_retried_then_succeeds(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    w = worker(aws, store=FlakyStore({5: points()}, fail_times=1))
    event = aws.receive()
    assert w.handle(event) == {"batchItemFailures": [{"itemIdentifier": event["Records"][0]["messageId"]}]}
    assert aws.jobs.get(job_id)["status"] == "queued"      # chờ lần thử sau, không kẹt ở running
    drain(aws, w)
    job = aws.jobs.get(job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 2


def test_job_fails_into_dlq_after_max_receives(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    w = worker(aws, store=FlakyStore({5: points()}, fail_times=99))
    assert drain(aws, w) == MAX_RECEIVES
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["attempts"] == MAX_RECEIVES
    assert job["error"] == {"code": "data_unavailable", "message": "point data is unavailable"}
    assert aws.count(aws.url) == 0 and aws.count(aws.dlq_url) == 1


def test_model_unavailable_is_retried(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]

    def broken():
        raise OSError("cannot download model")

    drain(aws, worker(aws, get_model=broken))
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["error"]["code"] == "model_unavailable"
    assert aws.count(aws.dlq_url) == 1


def test_input_error_fails_without_retry(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs?start=2010-01-01T00:00:00Z").json()["job_id"]
    assert drain(aws, worker(aws)) == 1
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["attempts"] == 1 and job["error"]["code"] == "no_points"
    assert aws.count(aws.url) == 0 and aws.count(aws.dlq_url) == 0


def test_malformed_message_goes_to_dlq(aws):
    aws.sqs.send_message(QueueUrl=aws.url, MessageBody="hello")
    drain(aws, worker(aws))
    assert aws.count(aws.dlq_url) == 1


def test_stale_running_job_is_claimed_again(aws):
    now = datetime.now(UTC)
    job = jobs_lib.new_job(5, None, None, now, 7)
    aws.jobs.create(job)
    first = aws.jobs.claim(job["job_id"], now, stale_s=150)
    assert first["status"] == "running" and first["attempts"] == 1
    assert aws.jobs.claim(job["job_id"], now + timedelta(seconds=10), stale_s=150) is None   # còn đang chạy
    second = aws.jobs.claim(job["job_id"], now + timedelta(seconds=200), stale_s=150)       # worker trước đã dừng
    assert second["attempts"] == 2
    # lần chạy cũ ghi kết quả muộn: bị từ chối, lần chạy mới ghi được
    assert not aws.jobs.finish(job["job_id"], 1, now, error={"code": "internal_error", "message": "x"})
    assert aws.jobs.finish(job["job_id"], 2, now, result={"ok": 1})
    assert aws.jobs.get(job["job_id"])["result"] == {"ok": 1}


def test_unknown_job_id_is_skipped(aws):
    aws.queue.send("3f6c1b0e-8a3d-4c41-9a51-6f0d2a7e9b12")
    assert drain(aws, worker(aws)) == 1
    assert aws.count(aws.dlq_url) == 0


def test_lambda_worker_handler(aws, lambda_env):  # noqa: F811
    lambda_env.setenv("JOBS_TABLE", "jobs")
    lambda_env.setenv("JOBS_QUEUE_URL", aws.url)
    fake_loads(lambda_env, None)
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    handler = lambda_handlers.worker
    # nguồn điểm của function là thư mục rỗng: user 5 không có, job failed ngay vì lỗi của input
    event = aws.receive()
    assert handler(event, None) == {"batchItemFailures": []}
    assert aws.jobs.get(job_id)["error"]["code"] == "user_not_found"
