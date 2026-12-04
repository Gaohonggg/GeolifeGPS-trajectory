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
    """Bảng job, hàng đợi và DLQ giống stack app (3 lần chạy, maxReceiveCount = 4)."""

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
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": MAX_RECEIVES + 1}),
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


def worker(aws, store=None, model=None, get_model=None, retry_delay_s=0, model_version=1):
    model = model or CountingModel()
    return Worker(store or FakeStore({5: points()}), aws.jobs, aws.queue, get_model or (lambda: model),
                  WorkerConfig(max_receives=MAX_RECEIVES, retry_delay_s=retry_delay_s, stale_s=150),
                  model_version=model_version)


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
    # 3 lần chạy, rồi lần nhận dư (không chạy model, không đổi job đã failed), rồi DLQ
    assert drain(aws, w) == MAX_RECEIVES + 1
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["attempts"] == MAX_RECEIVES
    assert job["error"] == {"code": "data_unavailable", "message": "point data is unavailable",
                            "stage": "reading_points"}
    assert "next_retry_at" not in job and "stage" not in job
    assert aws.count(aws.url) == 0 and aws.count(aws.dlq_url) == 1


def test_model_unavailable_is_retried(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]

    def broken():
        raise OSError("cannot download model")

    drain(aws, worker(aws, get_model=broken))
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["error"]["code"] == "model_unavailable"
    assert job["error"]["stage"] == "waiting_model"
    assert aws.count(aws.dlq_url) == 1


def test_input_error_fails_without_retry(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs?start=2010-01-01T00:00:00Z").json()["job_id"]
    assert drain(aws, worker(aws)) == 1
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["attempts"] == 1 and job["error"]["code"] == "no_points"
    assert job["error"]["stage"] == "reading_points"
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
    job = aws.jobs.get(job_id)
    assert job["error"]["code"] == "user_not_found"
    assert job["model_version"] == 1          # registry version trong MODEL_URI của function


# ---- model version ----

def test_job_records_model_version_of_worker(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
        assert "model_version" not in c.get(f"/v1/jobs/{job_id}").json()
        drain(aws, worker(aws, model_version=3))
        assert c.get(f"/v1/jobs/{job_id}").json()["model_version"] == 3


def test_retry_runs_model_of_worker_that_receives_it(aws):
    # lần chạy đầu ở version cũ lỗi tạm thời; giữa hai lần, alias của worker đổi sang version chứa model mới
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    old = worker(aws, store=FlakyStore({5: points()}, fail_times=1), model_version=1)
    aws.ack(event := aws.receive(), old.handle(event))
    assert aws.jobs.get(job_id)["model_version"] == 1
    drain(aws, worker(aws, model_version=3))
    job = aws.jobs.get(job_id)
    assert job["status"] == "succeeded" and job["attempts"] == 2 and job["model_version"] == 3


# ---- tiến độ ----

class StageSpy(FakeStore):
    """Ghi lại `stage` của job trong bảng lúc worker đọc điểm."""

    def __init__(self, users, aws):
        super().__init__(users)
        self.aws, self.job_id, self.seen = aws, None, []

    def fetch_points(self, user_id, start=None, end=None):
        self.seen.append(self.aws.jobs.get(self.job_id)["stage"])
        return super().fetch_points(user_id, start, end)


class StageSpyModel(CountingModel):
    def __init__(self, spy: StageSpy):
        super().__init__()
        self.spy = spy

    def predict(self, pts):
        self.spy.seen.append(self.spy.aws.jobs.get(self.spy.job_id)["stage"])
        return super().predict(pts)


def test_stage_follows_each_step(aws):
    spy = StageSpy({5: points()}, aws)
    with api(aws) as c:
        spy.job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    seen_at_claim = []

    def get_model():
        seen_at_claim.append(aws.jobs.get(spy.job_id)["stage"])
        return model

    model = StageSpyModel(spy)
    drain(aws, worker(aws, store=spy, get_model=get_model))
    assert seen_at_claim == ["waiting_model"]
    assert spy.seen == ["reading_points", "predicting"]
    job = aws.jobs.get(spy.job_id)
    assert job["status"] == "succeeded"
    assert not {"stage", "stage_started_at", "next_retry_at", "error"} & job.keys()


def test_running_job_shows_stage_and_retry_after(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
        queued = c.get(f"/v1/jobs/{job_id}")
        now = datetime.now(UTC)
        aws.jobs.claim(job_id, now, stale_s=150)
        aws.jobs.set_stage(job_id, 1, "predicting", now)
        running = c.get(f"/v1/jobs/{job_id}")
        aws.jobs.finish(job_id, 1, now, result={"ok": 1})
        done = c.get(f"/v1/jobs/{job_id}")
    assert queued.headers["retry-after"] == "1"
    body = running.json()
    assert body["status"] == "running" and body["stage"] == "predicting"
    assert body["stage_started_at"] == jobs_lib.iso_ms(now)
    assert running.headers["retry-after"] == "1"
    assert "retry-after" not in done.headers and "stage" not in done.json()


def test_retry_keeps_error_and_next_retry_at(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
        w = worker(aws, store=FlakyStore({5: points()}, fail_times=1), retry_delay_s=30)
        before = datetime.now(UTC)
        w.handle(aws.receive())
        r = c.get(f"/v1/jobs/{job_id}")
    job = r.json()
    assert job["status"] == "queued" and job["attempts"] == 1 and "stage" not in job
    assert job["error"] == {"code": "data_unavailable", "message": "point data is unavailable",
                            "stage": "reading_points"}
    retry_at = jobs_lib.parse_iso_ms(job["next_retry_at"])
    assert timedelta(seconds=29) < retry_at - before < timedelta(seconds=32)
    assert 25 <= int(r.headers["retry-after"]) <= 31
    # lần chạy sau xoá lỗi và lúc thử lại của lần trước
    claimed = aws.jobs.claim(job_id, datetime.now(UTC), stale_s=150)
    assert claimed["attempts"] == 2 and claimed["stage"] == "waiting_model"
    assert "error" not in claimed and "next_retry_at" not in claimed


def test_worker_stopped_on_every_attempt_marks_job_crashed(aws):
    """Worker bị dừng (timeout, hết RAM) ở cả 3 lần chạy, sau khi đã ghi `predicting`: lần nhận thứ 4 ghi `failed`."""
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]
    model = CountingModel()
    w = worker(aws, model=model)
    t = datetime.now(UTC) - timedelta(seconds=1000)
    for attempt in range(1, MAX_RECEIVES + 1):
        event = aws.receive()
        assert int(event["Records"][0]["attributes"]["ApproximateReceiveCount"]) == attempt
        # việc worker kịp làm trước khi bị dừng; không trả lời, message hiện lại sau visibility timeout
        assert aws.jobs.claim(job_id, t, stale_s=150)["attempts"] == attempt
        aws.jobs.set_stage(job_id, attempt, "predicting", t)
        aws.sqs.change_message_visibility(QueueUrl=aws.url, ReceiptHandle=event["Records"][0]["receiptHandle"],
                                          VisibilityTimeout=0)
        t += timedelta(seconds=200)
    event = aws.receive()
    assert w.handle(event) == {"batchItemFailures": [{"itemIdentifier": event["Records"][0]["messageId"]}]}
    assert model.calls == 0
    job = aws.jobs.get(job_id)
    assert job["status"] == "failed" and job["attempts"] == MAX_RECEIVES
    assert job["error"]["code"] == "worker_crashed" and job["error"]["stage"] == "predicting"
    assert not {"stage", "stage_started_at"} & job.keys()
    assert aws.receive() is None and aws.count(aws.dlq_url) == 1


def test_crashed_mark_does_not_touch_a_running_attempt(aws):
    now = datetime.now(UTC)
    job = jobs_lib.new_job(5, None, None, now, 7)
    aws.jobs.create(job)
    aws.jobs.claim(job["job_id"], now, stale_s=150)
    assert aws.jobs.fail_abandoned(job["job_id"], now + timedelta(seconds=10), 150, "x") is None
    assert aws.jobs.get(job["job_id"])["status"] == "running"


def test_attempt_that_lost_its_claim_stops_before_model(aws):
    with api(aws) as c:
        job_id = c.post("/v1/users/5/prediction-jobs").json()["job_id"]

    class Overtaken(FakeStore):
        def fetch_points(self, user_id, start=None, end=None):
            # lần chạy này bị coi là đã dừng: một lần nhận sau claim lại job
            aws.jobs.claim(job_id, datetime.now(UTC) + timedelta(seconds=200), stale_s=150)
            return super().fetch_points(user_id, start, end)

    model = CountingModel()
    w = worker(aws, store=Overtaken({5: points()}), model=model)
    assert w.handle(aws.receive()) == {"batchItemFailures": []}
    assert model.calls == 0
    job = aws.jobs.get(job_id)
    assert job["status"] == "running" and job["attempts"] == 2 and job["stage"] == "waiting_model"
