"""Load test sync và async trên HTTP API: chạy Locust theo từng tổ hợp, đọc log Lambda, in bảng số liệu.

    uv run python measure_aws/load_test.py run [--modes sync async] [--groups light heavy] [--levels 1 5 20]
                                           [--duration 60] [--burst 100]
    (`--levels` không kèm giá trị: chỉ chạy hai lần gửi dồn)
    uv run python measure_aws/load_test.py report measure_aws/results/<thời điểm>

`run` ghi vào `measure_aws/results/<thời điểm>/`:
- `<mode>_<group>_<level>.jsonl`: mỗi request một dòng (measure_aws/locustfile.py); `runs.json`: khung giờ mỗi lần chạy.
- `<...>.lambda.json`: dòng `platform.report` của function trong khung giờ đó (thời gian chạy, init, RAM).
- `sync_burst_<n>.jsonl`: n request sync nặng gửi cùng lúc, không thử lại.
- `burst_<n>.jsonl`: trạng thái cuối của từng job trong lần gửi dồn n job nặng, đọc thẳng từ DynamoDB.

`report` tính lại bảng và vẽ biểu đồ từ thư mục đó mà không gọi AWS.

Concurrency đạt được tính từ dòng `platform.report`: mỗi lần gọi chiếm khoảng [kết thúc − init − duration, kết thúc],
số khoảng chồng lên nhau nhiều nhất là số environment chạy cùng lúc. Độ sâu hàng đợi tính từ mốc thời gian của job:
tại thời điểm t, job đang chờ khi created_at ≤ t < started_at, đang chạy khi started_at ≤ t < finished_at.
`ApproximateNumberOfMessages` của SQS không dùng được ở độ phân giải vài giây: giá trị xấp xỉ, cập nhật trễ và nhảy
về 0 giữa lúc hàng đợi còn message.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import boto3
import httpx

ROOT = Path(__file__).resolve().parents[1]
LOCUSTFILE = ROOT / "measure_aws" / "locustfile.py"
RESULTS = ROOT / "measure_aws" / "results"
APP_DIR = ROOT / "infra" / "app"
FUNCTIONS = {"sync": "geolife-api", "async": "geolife-worker"}
# CloudWatch Logs nhận dòng REPORT trễ vài chục giây sau lần gọi
LOG_DELAY_S = 60
PAUSE_S = 15
HEAVY = [14, 67, 84, 126, 4, 22, 3, 144, 85, 167, 30, 25, 10, 68, 163, 17, 41, 128, 153]


def tf_output(name: str) -> str:
    return subprocess.run(["terraform", f"-chdir={APP_DIR}", "output", "-raw", name],
                          check=True, capture_output=True, text=True).stdout.strip()


def iso_s(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ---- lấy số liệu ----

def lambda_reports(logs, function: str, start: float, end: float) -> list[dict]:
    """Dòng `platform.report` của function trong [start, end] (giây epoch), kèm thời điểm và log stream."""
    out = []
    for page in logs.get_paginator("filter_log_events").paginate(
            logGroupName=f"/aws/lambda/{function}", startTime=int(start * 1000), endTime=int(end * 1000),
            filterPattern='{ $.type = "platform.report" }'):
        for e in page["events"]:
            m = json.loads(e["message"])["record"]["metrics"]
            out.append({"end": e["timestamp"] / 1000, "stream": e["logStreamName"],
                        "durationMs": m["durationMs"], "initMs": m.get("initDurationMs"),
                        "maxMemoryMB": m["maxMemoryUsedMB"]})
    return out


def start_locust(mode: str, group: str, level: int, duration: int, url: str, out: Path) -> subprocess.Popen:
    """Chạy Locust ở process riêng, không chờ; `terminate()` để dừng sớm."""
    env = os.environ | {"LOAD_GROUP": group, "LOAD_OUT": str(out)}
    log = out.with_suffix(".locust.log").open("w")   # bảng tổng kết và lỗi của Locust
    cls = "SyncUser" if mode == "sync" else "AsyncUser"
    # stop-timeout: user đang giữa chừng được làm xong request / job hiện tại thay vì bị cắt
    return subprocess.Popen(["locust", "-f", str(LOCUSTFILE), "--headless", "-u", str(level), "-r", str(level),
                             "-t", f"{duration}s", "--stop-timeout", "40" if mode == "sync" else "300",
                             "--host", url, "--only-summary", "--loglevel", "WARNING", cls],
                            env=env, stdout=subprocess.DEVNULL, stderr=log)


def run_locust(mode: str, group: str, level: int, duration: int, url: str, out: Path) -> None:
    proc = start_locust(mode, group, level, duration, url, out)
    if proc.wait() != 0:
        raise subprocess.CalledProcessError(proc.returncode, "locust")


def sync_burst(n: int, url: str, out: Path) -> None:
    """Gửi n request sync của nhóm nặng cùng lúc, mỗi request một lần, ghi như measure_aws/locustfile.py."""
    def call(i: int) -> dict:
        user = HEAVY[i % len(HEAVY)]
        t = time.time()
        t0 = time.perf_counter()
        try:
            r = httpx.post(f"{url}/v1/users/{user}/predictions", timeout=35)
            status, body, cold = r.status_code, r.json(), r.headers.get("x-cold-start") == "1"
        except (httpx.HTTPError, ValueError):
            status, body, cold = 0, {}, False
        model = body.get("model", {}).get("name") if status == 200 else None
        return {"kind": "sync", "user": user, "status": status, "t": t, "s": time.perf_counter() - t0,
                "model": model, "cold": cold}

    with ThreadPoolExecutor(n) as pool:
        recs = list(pool.map(call, range(n)))
    with out.open("w") as f:
        for rec in recs:
            f.write(json.dumps(rec) + "\n")


def burst(n: int, url: str, out: Path, ddb, table: str) -> tuple[float, float]:
    """Gửi n job của nhóm nặng nhanh nhất có thể (thử lại khi bị 429), chờ tới khi mọi job xong."""
    def submit(i: int) -> str | None:
        user = HEAVY[i % len(HEAVY)]
        for _ in range(30):
            r = httpx.post(f"{url}/v1/users/{user}/prediction-jobs", timeout=30)
            if r.status_code == 202:
                return r.json()["job_id"]
            time.sleep(1)
        return None

    t0 = time.time()
    with ThreadPoolExecutor(20) as pool:
        ids = [j for j in pool.map(submit, range(n)) if j]
    submitted = time.time()
    pending, done = set(ids), {}
    while pending and time.time() - t0 < 1800:
        time.sleep(5)
        batch = list(pending)
        for i in range(0, len(batch), 100):
            keys = [{"job_id": {"S": j}} for j in batch[i:i + 100]]
            resp = ddb.batch_get_item(RequestItems={table: {"Keys": keys}})
            for item in resp["Responses"][table]:
                status = item["status"]["S"]
                if status in ("succeeded", "failed"):
                    pending.discard(item["job_id"]["S"])
                    done[item["job_id"]["S"]] = {k: next(iter(v.values())) for k, v in item.items()
                                                 if k in ("job_id", "user_id", "status", "attempts",
                                                          "created_at", "started_at", "finished_at")}
    with out.open("w") as f:
        for d in done.values():
            f.write(json.dumps(d) + "\n")
    return t0, submitted


def cmd_run(a) -> Path:
    out_dir = RESULTS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True)
    url = a.url or tf_output("url")
    session = boto3.Session(region_name=os.environ.get("AWS_REGION"))
    logs, ddb = session.client("logs"), session.client("dynamodb")
    table = tf_output("jobs_table")
    runs = []
    for mode in a.modes:
        for group in a.groups:
            for level in a.levels:
                name = f"{mode}_{group}_{level}"
                print(f"{datetime.now():%H:%M:%S} {name}", flush=True)
                start = time.time()
                run_locust(mode, group, level, a.duration, url, out_dir / f"{name}.jsonl")
                end = time.time()
                runs.append({"name": name, "mode": mode, "group": group, "level": level, "start": start, "end": end})
                time.sleep(PAUSE_S)
    if a.burst:
        name = f"sync_burst_{a.burst}"
        print(f"{datetime.now():%H:%M:%S} {name}", flush=True)
        start = time.time()
        sync_burst(a.burst, url, out_dir / f"{name}.jsonl")
        runs.append({"name": name, "mode": "sync_burst", "group": "heavy", "level": a.burst,
                     "start": start, "end": time.time()})
        time.sleep(PAUSE_S)
        name = f"burst_{a.burst}"
        print(f"{datetime.now():%H:%M:%S} {name}", flush=True)
        start, submitted = burst(a.burst, url, out_dir / f"{name}.jsonl", ddb, table)
        end = time.time()
        runs.append({"name": name, "mode": "burst", "group": "heavy", "level": a.burst,
                     "start": start, "submitted": submitted, "end": end})
    (out_dir / "runs.json").write_text(json.dumps(runs, indent=1))
    print(f"chờ {LOG_DELAY_S} giây cho log Lambda", flush=True)
    time.sleep(LOG_DELAY_S)
    for r in runs:
        function = FUNCTIONS["sync" if r["mode"] in ("sync", "sync_burst") else "async"]
        reps = lambda_reports(logs, function, r["start"] - 1, r["end"] + 5)
        (out_dir / f"{r['name']}.lambda.json").write_text(json.dumps(reps))
    return out_dir


# ---- thống kê ----

def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q / 100
    lo = int(k)
    return v[lo] + (v[min(lo + 1, len(v) - 1)] - v[lo]) * (k - lo)


def max_overlap(intervals: list[tuple[float, float]]) -> int:
    events = sorted([(s, 1) for s, _ in intervals] + [(e, -1) for _, e in intervals], key=lambda x: (x[0], x[1]))
    cur = best = 0
    for _, d in events:
        cur += d
        best = max(best, cur)
    return best


def queue_depth(jobs: list[dict], step: float = 0.1) -> list[tuple[float, int, int]]:
    """(t, số job đang chờ, số job đang chạy) mỗi `step` giây, từ created_at / started_at / finished_at."""
    spans = [(iso_s(j["created_at"]), iso_s(j["started_at"]), iso_s(j["finished_at"])) for j in jobs]
    if not spans:
        return []
    t, end, out = min(c for c, _, _ in spans), max(f for _, _, f in spans), []
    while t <= end:
        out.append((t, sum(c <= t < s for c, s, _ in spans), sum(s <= t < f for _, s, f in spans)))
        t += step
    return out


def read_jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def lambda_stats(reps: list[dict]) -> dict:
    intervals = [(r["end"] - (r["durationMs"] + (r["initMs"] or 0)) / 1000, r["end"]) for r in reps]
    return {"invocations": len(reps), "cold": sum(r["initMs"] is not None for r in reps),
            "environments": len({r["stream"] for r in reps}), "concurrency": max_overlap(intervals),
            "init_s": [r["initMs"] / 1000 for r in reps if r["initMs"]],
            "max_memory_mb": max((r["maxMemoryMB"] for r in reps), default=None)}


def summarize(out_dir: Path) -> list[dict]:
    rows = []
    for r in json.loads((out_dir / "runs.json").read_text()):
        recs = read_jsonl(out_dir / f"{r['name']}.jsonl")
        lam = lambda_stats(json.loads((out_dir / f"{r['name']}.lambda.json").read_text()))
        row = dict(r) | {"lambda": lam}
        if r["mode"] == "sync_burst":
            ok = [x for x in recs if x["status"] == 200]
            row |= {"requests": len(recs), "ok": len(ok),
                    "status": {str(s): sum(x["status"] == s for x in recs) for s in sorted({x["status"] for x in recs})},
                    "status_s": {str(s): [x["s"] for x in recs if x["status"] == s] for s in {x["status"] for x in recs}},
                    "client_cold": sum(x["cold"] for x in ok), "p50": pct([x["s"] for x in ok], 50),
                    "max_s": max((x["s"] for x in ok), default=None),
                    "drain_s": max(x["t"] + x["s"] for x in recs) - r["start"]}
        elif r["mode"] == "sync":
            ok = [x for x in recs if x["status"] == 200]
            span = max(x["t"] + x["s"] for x in recs) - min(x["t"] for x in recs)
            by_model = {m: sum(x["model"] == m for x in ok) for m in sorted({x["model"] for x in ok})}
            # Khi đang canary, `canary_weight` % request vào model của challenger: latency tính trên model nhận nhiều
            # request nhất, bỏ request có cold start; các model còn lại ghi riêng ở `other_models`
            main = max(by_model, key=by_model.get) if by_model else None
            lat = [x["s"] for x in ok if not x["cold"] and x["model"] == main]
            other = {m: [x["s"] for x in ok if not x["cold"] and x["model"] == m] for m in by_model if m != main}
            row |= {"requests": len(recs), "ok": len(ok),
                    "status": {str(s): sum(x["status"] == s for x in recs) for s in sorted({x["status"] for x in recs})},
                    # API Gateway cắt request ở 30 giây và trả 503; status 0 là client timeout / lỗi kết nối
                    "timeouts": sum(x["status"] == 0 or x["s"] >= 29.5 for x in recs),
                    "client_cold": sum(x["cold"] for x in ok),
                    "throughput": len(ok) / span, "p50": pct(lat, 50), "p95": pct(lat, 95), "p99": pct(lat, 99),
                    "cold_s": [x["s"] for x in ok if x["cold"]],
                    "model": main, "by_model": by_model,
                    "other_models": {m: {"p50": pct(v, 50), "p95": pct(v, 95), "p99": pct(v, 99)}
                                     for m, v in other.items()}}
        elif r["mode"] == "async":
            subs = [x for x in recs if x["kind"] == "submit"]
            polls = [x for x in recs if x["kind"] == "poll"]
            jobs = [x for x in recs if x["kind"] == "job" and x["status"] == "succeeded"]
            wait = [iso_s(j["started_at"]) - iso_s(j["created_at"]) for j in jobs]
            proc = [iso_s(j["finished_at"]) - iso_s(j["started_at"]) for j in jobs]
            total = [iso_s(j["finished_at"]) - iso_s(j["created_at"]) for j in jobs]
            span = (max(iso_s(j["finished_at"]) for j in jobs) - min(x["t"] for x in subs)) if jobs else 0
            row["queue_max"] = max((w for _, w, _ in queue_depth(jobs)), default=0)
            accepted = [x["s"] for x in subs if x["status"] == 202]
            row |= {"submits": len(subs), "accepted": len(accepted),
                    "submit_status": {str(s): sum(x["status"] == s for x in subs)
                                      for s in sorted({x["status"] for x in subs})},
                    "polls": len(polls), "polls_429": sum(x["status"] == 429 for x in polls),
                    "jobs": len(jobs), "failed": sum(x["kind"] == "job" and x["status"] != "succeeded" for x in recs),
                    "retried": sum(j["attempts"] > 1 for j in jobs),
                    "throughput": len(jobs) / span if span else 0,
                    "accept_p50": pct(accepted, 50), "accept_p95": pct(accepted, 95),
                    "wait_p50": pct(wait, 50), "wait_p95": pct(wait, 95),
                    "proc_p50": pct(proc, 50), "proc_p95": pct(proc, 95),
                    "total_p50": pct(total, 50), "total_p95": pct(total, 95), "total_p99": pct(total, 99),
                    "client_p50": pct([j["client_s"] for j in jobs], 50),
                    "client_p95": pct([j["client_s"] for j in jobs], 95)}
        else:
            jobs = [j for j in recs if j["status"] == "succeeded"]
            wait = [iso_s(j["started_at"]) - iso_s(j["created_at"]) for j in jobs]
            proc = [iso_s(j["finished_at"]) - iso_s(j["started_at"]) for j in jobs]
            last = max((iso_s(j["finished_at"]) for j in jobs), default=r["start"])
            row["queue_max"] = max((w for _, w, _ in queue_depth(jobs)), default=0)
            row |= {"jobs": len(jobs), "failed": len(recs) - len(jobs), "submit_s": r["submitted"] - r["start"],
                    "drain_s": last - r["start"], "throughput": len(jobs) / (last - r["start"]),
                    "wait_p50": pct(wait, 50), "wait_max": max(wait, default=None),
                    "proc_p50": pct(proc, 50), "proc_p95": pct(proc, 95)}
        rows.append(row)
    return rows


def fmt_range(v: list[float]) -> str:
    return f(min(v), 1) if len(v) == 1 else f"{f(min(v), 1)}–{f(max(v), 1)}"


def f(x, d: int = 2) -> str:
    return "-" if x is None else f"{x:.{d}f}".replace(".", ",")


def print_tables(rows: list[dict]) -> None:
    sync = [r for r in rows if r["mode"] == "sync"]
    if sync:
        print("\n### Sync\n")
        print("p50 / p95 / p99: request 200 của model nhận nhiều request nhất, không tính request có cold start.\n")
        print("| Nhóm | Đồng thời | Request | 200 | Mã khác | p50 (s) | p95 (s) | p99 (s) | Throughput (req/s) "
              "| Timeout 30 s | Cold start: số, thời gian (s) | Concurrency Lambda | stay_point / dbscan |")
        print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in sync:
            other = ", ".join(f"{k}: {v}" for k, v in r["status"].items() if k != "200") or "-"
            print(f"| {r['group']} | {r['level']} | {r['requests']} | {r['ok']} | {other} | {f(r['p50'])} | "
                  f"{f(r['p95'])} | {f(r['p99'])} | {f(r['throughput'], 1)} | {r['timeouts']} | "
                  f"{r['client_cold']}{' (' + fmt_range(r['cold_s']) + ')' if r['cold_s'] else ''} | "
                  f"{r['lambda']['concurrency']} | {r['by_model'].get('stay_point', 0)} / {r['by_model'].get('dbscan', 0)} |")
    asyn = [r for r in rows if r["mode"] == "async"]
    if asyn:
        print("\n### Async\n")
        print("| Nhóm | Đồng thời | Job xong | Nhận 202 p50 (s) | Chờ hàng đợi p50 / p95 (s) | Xử lý p50 / p95 (s) "
              "| Tới khi có kết quả p50 / p95 / p99 (s) | Phía client p50 (s) | Throughput (job/s) | Hàng đợi tối đa "
              "| Cold start worker | Concurrency worker | Poll 429 |")
        print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in asyn:
            print(f"| {r['group']} | {r['level']} | {r['jobs']} | {f(r['accept_p50'])} | {f(r['wait_p50'])} / "
                  f"{f(r['wait_p95'])} | {f(r['proc_p50'])} / {f(r['proc_p95'])} | {f(r['total_p50'])} / "
                  f"{f(r['total_p95'])} / {f(r['total_p99'])} | {f(r['client_p50'])} | {f(r['throughput'], 1)} | "
                  f"{r['queue_max']} | {r['lambda']['cold']} | {r['lambda']['concurrency']} | "
                  f"{r['polls_429']}/{r['polls']} |")
    for r in rows:
        if r["mode"] == "sync_burst":
            print(f"\n### Gửi dồn {r['level']} request sync nặng\n")
            for k, v in r["status_s"].items():
                print(f"- `{k}`: {len(v)} request, {fmt_range(v)} s")
            print(f"- Request 200 có cold start: {r['client_cold']}; 200 p50 {f(r['p50'])} s, lâu nhất {f(r['max_s'])} s")
            print(f"- Xong hết sau {f(r['drain_s'], 1)} s; function: concurrency {r['lambda']['concurrency']}, "
                  f"cold start {r['lambda']['cold']}")
        if r["mode"] == "burst":
            print(f"\n### Gửi dồn {r['level']} job nặng\n")
            print(f"- Gửi xong sau {f(r['submit_s'], 1)} s; job xong: {r['jobs']}, failed: {r['failed']}")
            print(f"- Xong hết sau {f(r['drain_s'], 1)} s; throughput {f(r['throughput'], 2)} job/s")
            print(f"- Hàng đợi tối đa {r['queue_max']} job; chờ p50 {f(r['wait_p50'], 1)} s, lâu nhất "
                  f"{f(r['wait_max'], 1)} s; xử lý p50 / p95 {f(r['proc_p50'])} / {f(r['proc_p95'])} s")
            print(f"- Worker: concurrency {r['lambda']['concurrency']}, cold start {r['lambda']['cold']}")


def plot(rows: list[dict], out_dir: Path, image_dir: Path | None) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    groups = [g for g in ("light", "heavy") if any(r["group"] == g and r["mode"] in ("sync", "async") for r in rows)]
    targets = [out_dir] + ([image_dir] if image_dir else [])
    if groups:
        plot_latency(rows, groups, targets, plt, matplotlib)
    plot_burst(rows, out_dir, targets, plt)


def plot_latency(rows, groups, targets, plt, matplotlib) -> None:
    fig, axes = plt.subplots(1, len(groups), figsize=(6 * len(groups), 4), squeeze=False)
    for ax, g in zip(axes[0], groups):
        for mode, key, style in (("sync", "p50", "-o"), ("sync", "p95", "--o"),
                                 ("async", "total_p50", "-s"), ("async", "total_p95", "--s")):
            pts = sorted((r["level"], r[key]) for r in rows if r["mode"] == mode and r["group"] == g
                         and r.get(key) is not None)
            if pts:
                ax.plot([p[0] for p in pts], [p[1] for p in pts], style,
                        label=f"{mode} {key.replace('total_', '')}")
        ax.set_title(f"Nhóm {'nhẹ' if g == 'light' else 'nặng'}")
        ax.set_xlabel("Số user đồng thời")
        ax.set_ylabel("Giây tới khi có kết quả")
        ax.set_xscale("log")
        ax.set_xticks([r["level"] for r in rows if r["mode"] in ("sync", "async")])
        ax.get_xaxis().set_major_formatter(matplotlib.ticker.ScalarFormatter())
        ax.grid(alpha=0.3)
        if ax.get_legend_handles_labels()[0]:
            ax.legend()
    fig.tight_layout()
    for d in targets:
        fig.savefig(d / "sync_vs_async_latency.png", dpi=120)
    plt.close(fig)


def plot_burst(rows, out_dir, targets, plt) -> None:
    for r in rows:
        if r["mode"] != "burst":
            continue
        q = queue_depth([j for j in read_jsonl(out_dir / f"{r['name']}.jsonl") if j["status"] == "succeeded"])
        fig, ax = plt.subplots(figsize=(7, 3.5))
        t0 = r["start"]
        ax.plot([t - t0 for t, _, _ in q], [w for _, w, _ in q], label="đang chờ trong hàng đợi")
        ax.plot([t - t0 for t, _, _ in q], [n for _, _, n in q], label="đang chạy trên worker")
        ax.set_xlabel("Giây từ lúc bắt đầu gửi")
        ax.set_ylabel("Job")
        ax.set_title(f"Hàng đợi khi gửi dồn {r['level']} job nặng")
        ax.grid(alpha=0.3)
        ax.legend()
        fig.tight_layout()
        for d in targets:
            fig.savefig(d / "sync_vs_async_burst_queue.png", dpi=120)
        plt.close(fig)


def cmd_report(out_dir: Path, image_dir: Path | None) -> None:
    rows = summarize(out_dir)
    (out_dir / "summary.json").write_text(json.dumps(rows, indent=1))
    print_tables(rows)
    plot(rows, out_dir, image_dir)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--url", default=os.environ.get("API_URL"))
    r.add_argument("--modes", nargs="+", default=["sync", "async"], choices=["sync", "async"])
    r.add_argument("--groups", nargs="+", default=["light", "heavy"], choices=["light", "heavy"])
    r.add_argument("--levels", nargs="*", type=int, default=[1, 5, 20])
    r.add_argument("--duration", type=int, default=60, help="giây mỗi lần chạy")
    r.add_argument("--burst", type=int, default=100,
                   help="số request sync và số job nặng gửi dồn sau cùng; 0 bỏ qua")
    r.add_argument("--images", type=Path, help="thư mục ghi thêm bản sao biểu đồ")
    p = sub.add_parser("report")
    p.add_argument("dir", type=Path)
    p.add_argument("--images", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        cmd_report(cmd_run(a), a.images)
    else:
        cmd_report(a.dir, a.images)


if __name__ == "__main__":
    main()
