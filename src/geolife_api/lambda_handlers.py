"""Handler của AWS Lambda: `api` cho API, `worker` cho job dự đoán bất đồng bộ.

Lambda không nhận HTTP. API Gateway (HTTP API) đóng gói request thành event JSON (payload v2) và gọi function; Lambda
giao event cho `api(event, context)`. Mangum đổi event thành request ASGI cho app FastAPI rồi đổi response thành dict
`{"statusCode", "headers", "body", ...}` để API Gateway trả về client. App FastAPI giống hệt khi chạy bằng uvicorn.

Image chạy `python -m awslambdaric geolife_api.lambda_handlers.api`. `awslambdaric` import module và lấy `api` trong
pha init của execution environment, trước request đầu tiên. Lần lấy `api` đầu tiên chạy `_init`: đọc cấu hình, dựng
app, nạp model. Model nạp ở đây chứ không trong lifespan của FastAPI vì Mangum chạy lifespan quanh từng lần gọi.

Pha init của function on-demand có trần 10 giây; quá trần thì Lambda bỏ init đó và chạy lại toàn bộ init trong request
đầu tiên, nên request chờ gần gấp đôi. Vì vậy model nạp ở thread nền và pha init chỉ chờ thread này tới
`INIT_BUDGET_S` giây (tính từ lúc bắt đầu import module):

- Nạp xong trong hạn: request đầu chạy ngay, như khi nạp tuần tự.
- Hết hạn: pha init vẫn kết thúc, thread tiếp tục nạp; request đầu tiên chờ phần còn lại.
- Nạp lỗi: thread nạp lại ngay. Lỗi xảy ra khi đã có request đang chờ thì request đó trả `503 model_unavailable`;
  request sau chờ lần nạp mới.

Function API còn nhận event `{"kind": "compute", "user_id": …}` do reader gọi thẳng khi bảng kết quả lưu sẵn không có
item dùng được (`geolife_api.precompute.compute`). Event này không đi qua Mangum: handler chạy
`predict_and_store` như endpoint sync và trả JSON thay cho response HTTP.

Response đầu tiên của mỗi environment có header `X-Cold-Start: 1` để phía client tách request có cold start khi đo.
Mỗi lần gọi, handler đặt `prediction_log.invocation` (Lambda version đang chạy, có phải lần gọi đầu của environment) để
dòng log dự đoán ghi kèm (`geolife_api.monitoring.prediction_log`).

Function worker dùng cùng image với `image_config.command = geolife_api.lambda_handlers.worker`. Hai event source
mapping gọi `worker`: hàng đợi job của client (`geolife_api.jobs.worker`) và hàng đợi tính sẵn
(`geolife_api.precompute.worker`). Handler chọn nhánh theo body của từng record: có `"kind": "precompute"` là message
tính sẵn, còn lại là job. Pha init nạp model theo cùng cách; message đầu tiên chờ model nếu pha init hết hạn trước khi
nạp xong.

Mỗi execution environment nạp đúng một model (`MODEL_URI`). Code thuật toán đi kèm từng model version (`code_paths`
của MLflow) và được import theo tên package `geolife`; hai version trong cùng tiến trình sẽ dùng chung module đã
import trước. Vì vậy hai model của canary nằm ở hai Lambda version, kể cả với worker.
"""
from __future__ import annotations

import time

# Mốc bắt đầu import module: hạn của pha init và thời gian import thư viện đều tính từ đây.
_IMPORT_START = time.perf_counter()

import logging
import threading
from collections.abc import Callable

from fastapi import FastAPI
from mangum import Mangum

from .app import model as model_lib
from .app.config import Settings
from .app.errors import ApiError
from .app.main import State, create_app, predict_and_store
from .jobs.worker import Worker, WorkerConfig
from .monitoring import prediction_log
from .precompute.compute import is_compute_event
from .precompute.queue import SqsPrecomputeQueue, is_precompute
from .precompute.worker import PrecomputeConfig, PrecomputeWorker

log = logging.getLogger(__name__)

Handler = Callable[[dict, object], dict]


class ModelLoader:
    """Nạp model từ `uri` ở thread nền, bắt đầu ngay khi tạo."""

    def __init__(self, uri: str):
        self.uri = uri
        self._start()

    def _start(self) -> None:
        self._done = threading.Event()
        self._model: model_lib.LoadedModel | None = None
        self._error: Exception | None = None
        threading.Thread(target=self._run, name="model-load", daemon=True).start()

    def _run(self) -> None:
        try:
            self._model = model_lib.load(self.uri)
        except Exception as e:   # giữ lỗi để báo ở get(), thread nền không có ai nhận exception
            self._error = e
        finally:
            self._done.set()

    def wait(self, timeout: float) -> bool:
        """Chờ tối đa `timeout` giây; True nếu đã nạp xong (thành công hoặc lỗi)."""
        return self._done.wait(max(timeout, 0.0))

    def loaded(self) -> bool:
        """Đã nạp xong và không lỗi."""
        return self._done.is_set() and self._error is None

    def get(self) -> model_lib.LoadedModel:
        """Chờ tới khi nạp xong. Nạp lỗi thì bắt đầu nạp lại ở nền rồi raise lỗi đó."""
        self._done.wait()
        if self._error is not None:
            error = self._error
            self._start()
            raise error
        return self._model


def make_handler(app: FastAPI, loader: ModelLoader | None = None) -> Handler:
    """Handler cho HTTP API payload v2 và event tính của reader; gắn `X-Cold-Start: 1` vào response HTTP đầu tiên.

    Có `loader` và app chưa có model: chờ `loader` trước khi xử lý.
    """
    adapter = Mangum(app, lifespan="off")
    state: State = app.state.geolife
    first = True

    def handler(event: dict, context) -> dict:
        nonlocal first
        _set_invocation(context, first)
        if state.model is None and loader is not None:
            t0 = time.perf_counter()
            if _take_model(state, loader):
                waited = {"modelWaitS": round(time.perf_counter() - t0, 3)}
                log.info("request waited %.2fs for the model", *waited.values(), extra=waited)
        if is_compute_event(event):
            response = compute(state, int(event["user_id"]))
            response["coldStart"] = first
        else:
            response = adapter(event, context)
            if first:
                response.setdefault("headers", {})["x-cold-start"] = "1"
        first = False
        return response

    return handler


def compute(state: State, user_id: int) -> dict:
    """Tính và ghi kết quả của user cho reader; response theo `geolife_api.precompute.compute`."""
    try:
        result, stored = predict_and_store(state, user_id, source="read_miss")
    except ApiError as e:
        return {"statusCode": e.status, "error": {"code": e.code, "message": e.message}}
    except Exception:
        log.exception("unexpected error computing user %s", user_id)
        return {"statusCode": 500, "error": {"code": "internal_error", "message": "unexpected error"}}
    return {"statusCode": 200, "result": result, "stored": None if stored is None else stored.metadata()}


def _take_model(state: State, loader: ModelLoader) -> bool:
    """Chờ `loader` rồi gắn model vào `state`; False nếu nạp lỗi."""
    try:
        state.model = loader.get()
    except Exception:
        # state.model vẫn None nên app trả 503 model_unavailable; loader đã bắt đầu nạp lại
        log.exception("cannot load model from %s, reloading", loader.uri)
        return False
    return True


def make_worker_handler(jobs: Worker, precompute: PrecomputeWorker | None = None) -> Handler:
    """Handler của function worker. Record tính sẵn đi tới `precompute`; không có `precompute` thì record đó được trả
    lại hàng đợi như mọi record không xử lý được."""
    first = True

    def process(record: dict) -> bool:
        if not is_precompute(record["body"]):
            return jobs.process(record)
        if precompute is None:
            log.error("precompute message %s received but PREDICTIONS_TABLE / PRECOMPUTE_QUEUE_URL are not set",
                      record["messageId"])
            return False
        return precompute.process(record)

    def handler(event: dict, context) -> dict:
        nonlocal first
        _set_invocation(context, first)
        first = False
        return {"batchItemFailures": [{"itemIdentifier": r["messageId"]}
                                      for r in event.get("Records", []) if not process(r)]}

    return handler


def _set_invocation(context, first: bool) -> None:
    # function_version là số Lambda version thực sự chạy (alias đã được Lambda đổi thành version)
    prediction_log.invocation.set({"lambdaVersion": getattr(context, "function_version", None), "coldStart": first})


def _init(name: str) -> Handler:
    t0 = time.perf_counter()
    logging.getLogger().setLevel(logging.INFO)
    s = Settings()
    loader = ModelLoader(s.model_uri)
    # dựng nguồn điểm, bảng job và handler trong lúc thread nền nạp model
    state = State.from_settings(s, function=name)
    if name == "api":
        handler = make_handler(create_app(state=state, settings=s), loader)
    else:
        if state.jobs is None or state.queue is None:
            raise RuntimeError("worker needs JOBS_TABLE and JOBS_QUEUE_URL")
        config = WorkerConfig(max_receives=s.job_max_receives, retry_delay_s=s.job_retry_delay_s,
                              stale_s=s.job_stale_s)
        version = prediction_log.registry_version(s.model_uri)
        jobs = Worker(state.store, state.jobs, state.queue, loader.get, config, monitor=state.monitor,
                      model_version=int(version) if version else None)
        precompute = None
        if state.predictions is not None and s.precompute_queue_url:
            precompute = PrecomputeWorker(state.store, state.predictions, SqsPrecomputeQueue(s.precompute_queue_url),
                                          loader.get, PrecomputeConfig(s.job_max_receives, s.job_retry_delay_s),
                                          monitor=state.monitor)
        handler = make_worker_handler(jobs, precompute)
    if loader.wait(s.init_budget_s - (time.perf_counter() - _IMPORT_START)) and name == "api":
        _take_model(state, loader)
    timings = {"importS": round(t0 - _IMPORT_START, 3), "initS": round(time.perf_counter() - _IMPORT_START, 3),
               "modelReady": loader.loaded()}
    log.info("%s init done for %s: import %.2fs, init %.2fs, model ready %s", name, s.model_uri, *timings.values(),
             extra=timings)
    return handler


_handlers: dict[str, Handler] = {}


def __getattr__(name: str) -> Handler:
    # Dựng handler khi được lấy lần đầu (pha init trên Lambda), không phải lúc import,
    # để test import được module mà không nạp model
    if name not in ("api", "worker"):
        raise AttributeError(name)
    if name not in _handlers:
        _handlers[name] = _init(name)
    return _handlers[name]
