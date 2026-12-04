"""Kết quả lưu sẵn với DynamoDB và SQS giả (moto): dispatcher, worker tính sẵn, endpoint đọc, endpoint sync ghi kết quả."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from geolife_api import lambda_handlers
from geolife_api.app.main import State, create_app
from geolife_api.precompute import handlers
from geolife_api.precompute.dispatch import choose_users, dispatch, read_manifest
from geolife_api.precompute.queue import PrecomputeMessage, SqsPrecomputeQueue, is_precompute
from geolife_api.precompute.reader import create_reader_app
from geolife_api.precompute.store import (DynamoPredictionTable, PredictionRecorder, PredictionsUnavailable, Serving,
                                          StoredPrediction, data_version, unusable_reason)
from geolife_api.precompute.worker import PrecomputeConfig, PrecomputeWorker

from .test_jobs import RESULT, CountingModel, FlakyStore
from .test_lambda_handler import Context, fake_loads, http_api_event, lambda_env  # noqa: F401  (fixture)
from .test_routes import FakeModel, FakeStore, points

REGION = "ap-southeast-1"
MAX_RECEIVES = 3
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
SERVING = Serving(model_versions=frozenset({1, 3}), data_version="v_2")


class Aws:
    """Bảng kết quả, hàng đợi tính sẵn và DLQ giống stack app (maxReceiveCount = số lần chạy)."""

    def __init__(self):
        self.db = boto3.client("dynamodb", region_name=REGION)
        self.sqs = boto3.client("sqs", region_name=REGION)
        self.db.create_table(TableName="predictions", BillingMode="PAY_PER_REQUEST",
                             KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"}],
                             AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "N"}])
        self.dlq_url = self.sqs.create_queue(QueueName="precompute-dlq")["QueueUrl"]
        dlq_arn = self.sqs.get_queue_attributes(QueueUrl=self.dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        self.url = self.sqs.create_queue(QueueName="precompute", Attributes={
            "VisibilityTimeout": "540",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": MAX_RECEIVES}),
        })["QueueUrl"]
        self.table = DynamoPredictionTable("predictions", self.db)
        self.queue = SqsPrecomputeQueue(self.url, self.sqs)

    def count(self, url: str) -> int:
        attrs = self.sqs.get_queue_attributes(
            QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
        return sum(int(v) for v in attrs["Attributes"].values())

    def receive(self) -> dict | None:
        """Event mà event source mapping gửi cho worker (batch 1), hoặc None nếu hàng đợi không có message hiện."""
        r = self.sqs.receive_message(QueueUrl=self.url, MaxNumberOfMessages=1, MessageSystemAttributeNames=["All"])
        if not r.get("Messages"):
            return None
        m = r["Messages"][0]
        return {"Records": [{"messageId": m["MessageId"], "receiptHandle": m["ReceiptHandle"], "body": m["Body"],
                             "attributes": m["Attributes"], "eventSource": "aws:sqs"}]}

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


def stored(model_version=1, data="v_2", expires_in=timedelta(days=7), source="precompute") -> StoredPrediction:
    result = {"user_id": 5, "n_points": 3, **RESULT}
    return StoredPrediction(user_id=5, result=result, model_version=model_version, data_version=data, source=source,
                            computed_at=NOW, expires_at=NOW + expires_in,
                            run_id="2026-12-04T09:00:00.000Z" if source == "precompute" else None)


def recorder(aws, model_version=1) -> PredictionRecorder:
    return PredictionRecorder(aws.table, model_version, "v_2", ttl_days=7)


def precompute_worker(aws, store=None, model=None, get_model=None, model_version=1) -> PrecomputeWorker:
    model = model or CountingModel()
    return PrecomputeWorker(store or FakeStore({5: points()}), recorder(aws, model_version), aws.queue,
                            get_model or (lambda: model),
                            PrecomputeConfig(max_receives=MAX_RECEIVES, retry_delay_s=0))


def run_all(aws, process, limit: int = 10) -> int:
    """Chạy worker như event source mapping tới khi hàng đợi không còn message hiện; trả số lần gọi."""
    calls = 0
    while calls < limit and (event := aws.receive()) is not None:
        failed = [{"itemIdentifier": r["messageId"]} for r in event["Records"] if not process(r)]
        aws.ack(event, {"batchItemFailures": failed})
        calls += 1
    return calls


# ---- bảng kết quả ----

def test_table_round_trip(aws):
    p = stored()
    aws.table.put(p)
    assert aws.table.get(5) == p
    assert aws.table.get(6) is None


def test_later_write_replaces_item(aws):
    aws.table.put(stored(model_version=1))
    aws.table.put(stored(model_version=3, source="sync"))
    p = aws.table.get(5)
    assert p.model_version == 3 and p.source == "sync" and p.run_id is None


def test_table_errors_are_reported(aws):
    with pytest.raises(PredictionsUnavailable):
        DynamoPredictionTable("missing", aws.db).get(5)


@pytest.mark.parametrize(("p", "usable"), [
    (stored(model_version=1), True),
    (stored(model_version=3), True),                       # challenger trong lúc canary
    (stored(model_version=2), False),                      # model không còn phục vụ
    (stored(data="v_1"), False),                           # bản dữ liệu khác
    (stored(expires_in=timedelta(0)), False),              # vừa hết hạn, DynamoDB chưa xoá
])
def test_unusable_reason(p, usable):
    assert (unusable_reason(p, SERVING, NOW) is None) == usable


def test_data_version_from_points_uri():
    assert data_version("s3://bucket/data/serving/v_2") == "v_2"
    assert data_version("/tmp/data/serving/v_1/") == "v_1"


# ---- message và dispatcher ----

def test_message_round_trip():
    m = PrecomputeMessage("2026-12-04T09:00:00.000Z", 83)
    assert PrecomputeMessage.parse(m.body()) == m and is_precompute(m.body())
    assert not is_precompute(json.dumps({"job_id": "x"})) and not is_precompute("not json")
    with pytest.raises(ValueError):
        PrecomputeMessage.parse(json.dumps({"kind": "precompute", "user_id": 83}))


def test_choose_users_is_fixed_by_seed_and_sorted():
    manifest = {"users": [{"user": u} for u in range(500, 0, -1)]}
    users = choose_users(manifest, 100, seed=42)
    assert users == sorted(users) and len(set(users)) == 100
    assert users == choose_users({"users": list(reversed(manifest["users"]))}, 100, seed=42)
    assert users != choose_users(manifest, 100, seed=7)
    assert choose_users({"users": [{"user": 3}, {"user": 1}]}, 100, seed=42) == [1, 3]


def test_read_manifest_from_directory(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"users": [{"user": 5}]}))
    assert read_manifest(str(tmp_path)) == {"users": [{"user": 5}]}


def test_dispatch_sends_one_message_per_user(aws):
    manifest = {"users": [{"user": u} for u in range(25)]}
    out = dispatch(manifest, aws.queue, 23, seed=42, now=NOW)
    assert out == {"run_id": "2026-12-04T09:00:00.000Z", "dispatched": 23}
    assert aws.count(aws.url) == 23          # 3 lần gọi SendMessageBatch: 10 + 10 + 3


def test_dispatch_handler(aws, monkeypatch, tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"users": [{"user": u} for u in range(10)]}))
    monkeypatch.setenv("POINTS_URI", str(tmp_path))
    monkeypatch.setenv("PRECOMPUTE_QUEUE_URL", aws.url)
    assert handlers.dispatch({"users": 4}, None)["dispatched"] == 4
    assert handlers.dispatch({}, None)["dispatched"] == 10      # PRECOMPUTE_USERS mặc định 100, manifest có 10
    assert aws.count(aws.url) == 14


# ---- worker tính sẵn ----

def test_worker_stores_result_of_its_model(aws):
    aws.queue.send_all([PrecomputeMessage("2026-12-04T09:00:00.000Z", 5)])
    w = precompute_worker(aws, model_version=3)
    assert run_all(aws, w.process) == 1
    p = aws.table.get(5)
    assert p.source == "precompute" and p.run_id == "2026-12-04T09:00:00.000Z" and p.model_version == 3
    assert p.data_version == "v_2" and timedelta(days=7) - timedelta(seconds=1) < p.expires_at - p.computed_at <= timedelta(days=7)
    assert p.result["home"] == RESULT["home"] and p.result["n_points"] == 3
    assert aws.count(aws.url) == 0


def test_duplicate_message_writes_same_result(aws):
    m = PrecomputeMessage("2026-12-04T09:00:00.000Z", 5)
    aws.queue.send_all([m, m])
    model = CountingModel()
    assert run_all(aws, precompute_worker(aws, model=model).process) == 2
    assert model.calls == 2 and aws.table.get(5).result["user_id"] == 5


def test_input_error_is_skipped_without_retry(aws):
    aws.queue.send_all([PrecomputeMessage("r", 999)])
    assert run_all(aws, precompute_worker(aws).process) == 1
    assert aws.table.get(999) is None and aws.count(aws.url) == 0 and aws.count(aws.dlq_url) == 0


def test_transient_error_is_retried_then_succeeds(aws):
    aws.queue.send_all([PrecomputeMessage("r", 5)])
    store = FlakyStore({5: points()}, fail_times=1)
    assert run_all(aws, precompute_worker(aws, store=store).process) == 2
    assert aws.table.get(5) is not None


def test_transient_error_goes_to_dlq_after_max_receives(aws):
    aws.queue.send_all([PrecomputeMessage("r", 5)])
    store = FlakyStore({5: points()}, fail_times=99)
    assert run_all(aws, precompute_worker(aws, store=store).process) == MAX_RECEIVES
    assert aws.table.get(5) is None and aws.count(aws.url) == 0 and aws.count(aws.dlq_url) == 1


def test_failed_write_is_retried(aws):
    aws.queue.send_all([PrecomputeMessage("r", 5)])
    w = precompute_worker(aws)
    w.recorder.table = DynamoPredictionTable("missing", aws.db)
    assert run_all(aws, w.process) == MAX_RECEIVES
    assert aws.count(aws.dlq_url) == 1


def test_model_unavailable_is_retried(aws):
    aws.queue.send_all([PrecomputeMessage("r", 5)])
    loads = iter([OSError("S3 unavailable"), None])

    def get_model():
        error = next(loads)
        if error is not None:
            raise error
        return FakeModel(RESULT)

    assert run_all(aws, precompute_worker(aws, get_model=get_model).process) == 2
    assert aws.table.get(5) is not None


def test_malformed_message_goes_to_dlq(aws):
    aws.sqs.send_message(QueueUrl=aws.url, MessageBody=json.dumps({"kind": "precompute"}))
    assert run_all(aws, precompute_worker(aws).process) == MAX_RECEIVES
    assert aws.count(aws.dlq_url) == 1


def test_lambda_worker_routes_precompute_and_job_messages(aws, lambda_env):  # noqa: F811
    from .test_jobs import Aws as JobsAws
    jobs = JobsAws()
    lambda_env.setenv("JOBS_TABLE", "jobs")
    lambda_env.setenv("JOBS_QUEUE_URL", jobs.url)
    lambda_env.setenv("PREDICTIONS_TABLE", "predictions")
    lambda_env.setenv("PRECOMPUTE_QUEUE_URL", aws.url)
    fake_loads(lambda_env, None)
    handler = lambda_handlers.worker
    # nguồn điểm của function là thư mục rỗng: user 5 không có, cả hai nhánh kết thúc bằng lỗi của input
    aws.queue.send_all([PrecomputeMessage("r", 5)])
    event = aws.receive()
    assert handler(event, Context()) == {"batchItemFailures": []}
    assert aws.table.get(5) is None
    jobs.queue.send("3f6c1b0e-8a3d-4c41-9a51-6f0d2a7e9b12")   # job không có trong bảng: bỏ qua
    assert handler(jobs.receive(), Context()) == {"batchItemFailures": []}


# ---- endpoint đọc ----

def reader_client(aws, now=NOW) -> TestClient:
    return TestClient(create_reader_app(aws.table, SERVING, clock=lambda: now))


def test_reader_returns_stored_result(aws):
    aws.table.put(stored(model_version=3))
    r = reader_client(aws).get("/v1/users/5/prediction")
    assert r.status_code == 200
    body = r.json()
    assert body["home"] == RESULT["home"] and body["user_id"] == 5
    assert body["precomputed"] == {"source": "precompute", "run_id": "2026-12-04T09:00:00.000Z",
                                   "computed_at": "2026-12-04T09:00:00.000Z", "expires_at": "2026-12-11T09:00:00.000Z",
                                   "model_version": 3, "data_version": "v_2"}


@pytest.mark.parametrize(("p", "code"), [
    (None, "not_precomputed"),
    (stored(model_version=2), "precomputed_stale"),
    (stored(data="v_1"), "precomputed_stale"),
    (stored(expires_in=timedelta(seconds=-1)), "precomputed_stale"),
])
def test_reader_404(aws, p, code):
    if p is not None:
        aws.table.put(p)
    r = reader_client(aws).get("/v1/users/5/prediction")
    assert r.status_code == 404 and r.json()["error"]["code"] == code and r.json()["error"]["message"]


def test_reader_503_when_table_unavailable(aws):
    c = TestClient(create_reader_app(DynamoPredictionTable("missing", aws.db), SERVING))
    r = c.get("/v1/users/5/prediction")
    assert r.status_code == 503 and r.json()["error"]["code"] == "precomputed_unavailable"


def test_reader_rejects_bad_user_id(aws):
    r = reader_client(aws).get("/v1/users/abc/prediction")
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"


def test_reader_lambda_handler(aws, monkeypatch):
    monkeypatch.setenv("PREDICTIONS_TABLE", "predictions")
    monkeypatch.setenv("SERVING_MODEL_VERSIONS", "1,3")
    monkeypatch.setenv("DATA_VERSION", "v_2")
    monkeypatch.setattr(handlers, "_reader", None)
    aws.table.put(stored(expires_in=timedelta(days=3650)))
    r = handlers.reader(http_api_event("GET", "/v1/users/5/prediction"), Context())
    assert r["statusCode"] == 200 and json.loads(r["body"])["precomputed"]["model_version"] == 1
    r = handlers.reader(http_api_event("GET", "/v1/users/6/prediction"), Context())
    assert r["statusCode"] == 404


# ---- endpoint sync ghi kết quả ----

def sync_client(aws, table=None) -> TestClient:
    rec = PredictionRecorder(table or aws.table, 1, "v_2", ttl_days=7)
    return TestClient(create_app(state=State(FakeStore({5: points()}), FakeModel(RESULT), predictions=rec)))


def test_sync_stores_result_without_time_range(aws):
    with sync_client(aws) as c:
        body = c.post("/v1/users/5/predictions").json()
    p = aws.table.get(5)
    assert p.source == "sync" and p.run_id is None and p.model_version == 1 and p.result == body
    r = reader_client(aws, now=p.computed_at).get("/v1/users/5/prediction")
    assert r.status_code == 200 and {k: v for k, v in r.json().items() if k != "precomputed"} == body


def test_sync_with_time_range_does_not_store(aws):
    with sync_client(aws) as c:
        assert c.post("/v1/users/5/predictions", params={"start": "2008-10-23T03:00:00Z"}).status_code == 200
    assert aws.table.get(5) is None


def test_sync_answers_when_store_fails(aws):
    with sync_client(aws, table=DynamoPredictionTable("missing", aws.db)) as c:
        r = c.post("/v1/users/5/predictions")
    assert r.status_code == 200 and r.json()["user_id"] == 5


def test_sync_without_table_does_not_store():
    with TestClient(create_app(state=State(FakeStore({5: points()}), FakeModel(RESULT)))) as c:
        assert c.post("/v1/users/5/predictions").status_code == 200
