"""Kịch bản Locust cho so sánh sync và async (measure_aws/load_test.py chạy file này, mỗi lần một lớp user).

    LOAD_GROUP=light LOAD_OUT=out.jsonl locust -f measure_aws/locustfile.py --headless -u 5 -r 5 -t 60s \
        --host <url> SyncUser

- `SyncUser`: gọi `POST /v1/users/{id}/predictions` liên tục, không nghỉ giữa hai request (closed-loop).
- `AsyncUser`: gửi job, poll `GET /v1/jobs/{id}` mỗi `LOAD_POLL_S` giây tới khi xong, rồi gửi job tiếp.

Bị từ chối (`429` throttling, `503` reserved concurrency) thì chờ `LOAD_BACKOFF_S` giây rồi thử lại, như một client
có backoff; không chờ thì user quay vòng hàng trăm request mỗi giây và chỉ đo được tốc độ API Gateway từ chối.

Mỗi request ghi một dòng JSON vào `LOAD_OUT`; thống kê tính ở measure_aws/load_test.py, không dùng bảng của Locust.
"""
from __future__ import annotations

import json
import os
import random
import time

from locust import HttpUser, constant, task

# Nhóm user theo số điểm (data/serving/v_1/manifest.json, 182 user): nhẹ là 8 user quanh trung vị (31–38 nghìn
# điểm), nặng là 19 user từ phân vị 90 trở lên (388 nghìn – 2,16 triệu điểm).
GROUPS = {
    "light": [89, 6, 147, 83, 70, 103, 75, 55],
    "heavy": [14, 67, 84, 126, 4, 22, 3, 144, 85, 167, 30, 25, 10, 68, 163, 17, 41, 128, 153],
}
USERS = GROUPS[os.environ.get("LOAD_GROUP", "light")]
POLL_S = float(os.environ.get("LOAD_POLL_S", "1"))
BACKOFF_S = float(os.environ.get("LOAD_BACKOFF_S", "1"))
JOB_TIMEOUT_S = float(os.environ.get("LOAD_JOB_TIMEOUT_S", "600"))
# Dưới giới hạn 30 giây của API Gateway cộng đường mạng: quá thì coi là client timeout.
HTTP_TIMEOUT_S = 35

_out = open(os.environ.get("LOAD_OUT", "load.jsonl"), "a", buffering=1)


def _record(**fields) -> None:
    _out.write(json.dumps(fields) + "\n")


def _call(client, method: str, path: str, name: str) -> tuple[int, float, float, dict | None, dict]:
    """(status, thời điểm bắt đầu, giây, body JSON, header); lỗi kết nối hay timeout trả status 0."""
    t = time.time()
    t0 = time.perf_counter()
    try:
        with client.request(method, path, name=name, timeout=HTTP_TIMEOUT_S, catch_response=True) as r:
            r.success()   # thống kê của Locust không dùng tới; tránh log lỗi cho mỗi 429
            status = r.status_code
            try:
                body = r.json()
            except ValueError:
                body = None
            headers = {k.lower(): v for k, v in r.headers.items()}
    except Exception:   # noqa: BLE001 - mọi lỗi tầng mạng đều tính là request thất bại
        return 0, t, time.perf_counter() - t0, None, {}
    return status, t, time.perf_counter() - t0, body, headers


class SyncUser(HttpUser):
    wait_time = constant(0)

    @task
    def predict(self) -> None:
        user = random.choice(USERS)
        status, t, s, body, headers = _call(self.client, "POST", f"/v1/users/{user}/predictions", "sync")
        model = body.get("model", {}).get("name") if status == 200 and body else None
        _record(kind="sync", user=user, status=status, t=t, s=s, model=model,
                cold=headers.get("x-cold-start") == "1")
        if status in (0, 429, 503):
            time.sleep(BACKOFF_S)


class AsyncUser(HttpUser):
    wait_time = constant(0)

    @task
    def job(self) -> None:
        user = random.choice(USERS)
        t_submit = time.time()
        status, t, s, body, _ = _call(self.client, "POST", f"/v1/users/{user}/prediction-jobs", "submit")
        _record(kind="submit", user=user, status=status, t=t, s=s)
        if status != 202:
            time.sleep(BACKOFF_S)
            return
        job_id = body["job_id"]
        while True:
            time.sleep(POLL_S)
            status, t, s, job, _ = _call(self.client, "GET", f"/v1/jobs/{job_id}", "poll")
            _record(kind="poll", user=user, status=status, t=t, s=s)
            if status == 200 and job["status"] in ("succeeded", "failed"):
                break
            if time.time() - t_submit > JOB_TIMEOUT_S:
                _record(kind="job", user=user, job_id=job_id, status="client_timeout", t=t_submit,
                        client_s=time.time() - t_submit)
                return
        result = job.get("result") or {}
        _record(kind="job", user=user, job_id=job_id, status=job["status"], t=t_submit,
                client_s=time.time() - t_submit, attempts=job["attempts"],
                created_at=job["created_at"], started_at=job.get("started_at"), finished_at=job.get("finished_at"),
                model=(result.get("model") or {}).get("name"), error=(job.get("error") or {}).get("code"))
