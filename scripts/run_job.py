"""Gửi một job dự đoán qua HTTP API, poll tới khi xong, in các mốc thời gian; tuỳ chọn so với endpoint sync.

    API_URL=<url> uv run python scripts/run_job.py 83 [--start ...] [--end ...] [--compare]

Mốc thời gian lấy từ job (giờ của server): chờ trong hàng đợi = started_at − created_at, chạy = finished_at −
started_at. Thời gian tới khi có kết quả phía client tính cả khoảng poll (mỗi `--poll` giây).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

import httpx


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _s(a: str, b: str) -> float:
    return (_t(b) - _t(a)).total_seconds()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("user", type=int)
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--url", default=os.environ.get("API_URL"), help="URL của API (mặc định: biến API_URL)")
    p.add_argument("--poll", type=float, default=0.5, help="giây giữa hai lần đọc job")
    p.add_argument("--timeout", type=float, default=900, help="giây chờ tối đa")
    p.add_argument("--compare", action="store_true", help="gọi endpoint sync và so kết quả (cùng model version)")
    a = p.parse_args(argv)
    if not a.url:
        p.error("thiếu --url hoặc API_URL")
    params = {k: v for k, v in (("start", a.start), ("end", a.end)) if v}

    with httpx.Client(base_url=a.url, timeout=60) as c:
        t0 = time.perf_counter()
        r = c.post(f"/v1/users/{a.user}/prediction-jobs", params=params)
        accepted_s = time.perf_counter() - t0
        if r.status_code != 202:
            print(f"{r.status_code} {r.text}")
            return 1
        print(f"202 sau {accepted_s * 1000:.0f} ms  job {r.json()['job_id']}")

        status = None
        while True:
            job = c.get(r.headers["location"]).json()
            if job["status"] != status:
                status = job["status"]
                print(f"{time.perf_counter() - t0:7.2f}s  {status}  attempts={job['attempts']}")
            if status in ("succeeded", "failed"):
                break
            if time.perf_counter() - t0 > a.timeout:
                print("hết thời gian chờ")
                return 1
            time.sleep(a.poll)
        client_s = time.perf_counter() - t0

    print(f"chờ trong hàng đợi {_s(job['created_at'], job['started_at']):.2f}s, "
          f"chạy {_s(job['started_at'], job['finished_at']):.2f}s, "
          f"tổng phía server {_s(job['created_at'], job['finished_at']):.2f}s, phía client {client_s:.2f}s")
    if status == "failed":
        print(json.dumps(job["error"], ensure_ascii=False))
        return 1
    result = job["result"]
    print(f"model {result['model']['name']} v{result['model']['version']}, {result['n_points']} điểm")

    if a.compare:
        with httpx.Client(base_url=a.url, timeout=60) as c:
            # đang canary thì request sync có thể vào version khác với version của job; gọi lại tới khi trùng
            for _ in range(30):
                sync = c.post(f"/v1/users/{a.user}/predictions", params=params).json()
                if sync.get("model") == result["model"]:
                    break
            else:
                print("không gặp response sync của cùng model version")
                return 1
        same = sync == result
        print("khớp response sync" if same else "KHÁC response sync")
        return 0 if same else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
