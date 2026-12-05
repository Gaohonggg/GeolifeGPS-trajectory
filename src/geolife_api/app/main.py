"""FastAPI app: `create_app(store=...)` với một `PointStore` (mặc định `S3PointStore` theo `POINTS_URI`).

Model nạp ở thread nền; trong lúc chưa nạp xong, /v1/health và endpoint dự đoán sync trả 503. Endpoint job không chạy
model nên vẫn nhận job trong lúc đó.

Kết quả trên toàn bộ điểm của user (không có `start` / `end`) được ghi vào bảng kết quả lưu sẵn
(`geolife_api.precompute.store`), đúng thứ `GET /v1/users/{id}/prediction` trả về. `predict_and_store` làm việc này
cho endpoint sync và cho lần tính mà reader yêu cầu khi bảng không có item dùng được
(`geolife_api.lambda_handlers`). Ghi lỗi thì vẫn trả kết quả.
"""
from __future__ import annotations

import logging
import math
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import yaml
from fastapi import APIRouter, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse

from ..jobs import store as jobs_lib
from . import model as model_lib
from .config import Settings
from .errors import ApiError, add_handlers
from ..monitoring.prediction_log import Monitor, registry_version
from ..precompute.store import (DynamoPredictionTable, PredictionRecorder, PredictionsUnavailable,
                                StoredPrediction, data_version)
from .points import S3PointStore
from .schemas import Health, UserPrediction
from .service import PointStore, check_request, predict_user

log = logging.getLogger(__name__)


class State:
    """Nguồn điểm GPS, model đang serve, bảng và hàng đợi job (None: chưa cấu hình job), log dự đoán (None: không ghi),
    bảng kết quả lưu sẵn (None: không ghi)."""

    def __init__(self, store: PointStore, model: model_lib.LoadedModel | None = None,
                 jobs: jobs_lib.JobStore | None = None, queue: jobs_lib.JobQueue | None = None,
                 job_ttl_days: float = 7.0, monitor: Monitor | None = None,
                 predictions: PredictionRecorder | None = None):
        self.store = store
        self.model = model
        self.jobs = jobs
        self.queue = queue
        self.job_ttl_days = job_ttl_days
        self.monitor = monitor
        self.predictions = predictions
        self.stop = threading.Event()

    @classmethod
    def from_settings(cls, s: Settings, store: PointStore | None = None, function: str = "api") -> State:
        """Nguồn điểm theo `POINTS_URI` (nếu không truyền `store`), job theo `JOBS_TABLE` / `JOBS_QUEUE_URL`,
        log dự đoán gắn nhãn `function` và registry version trong `MODEL_URI`, bảng kết quả theo `PREDICTIONS_TABLE`."""
        jobs, queue = jobs_lib.from_settings(s.jobs_table, s.jobs_queue_url)
        return cls(store or S3PointStore(s.points_uri), jobs=jobs, queue=queue, job_ttl_days=s.job_ttl_days,
                   monitor=Monitor(function, s.model_uri), predictions=_recorder(s))


def _recorder(s: Settings) -> PredictionRecorder | None:
    """Ghi kết quả khi có bảng và biết registry version của model: item không có version thì reader không kiểm được."""
    version = registry_version(s.model_uri)
    if not s.predictions_table or version is None:
        return None
    return PredictionRecorder(DynamoPredictionTable(s.predictions_table), int(version), data_version(s.points_uri),
                              s.predictions_ttl_days)


def _load_model_forever(state: State, uri: str, retry_s: float) -> None:
    while not state.stop.is_set():
        try:
            state.model = model_lib.load(uri)
            log.info("serving %s v%s from %s", state.model.info.name, state.model.info.version, uri)
            return
        except Exception:
            log.exception("cannot load %s, retrying in %.0fs", uri, retry_s)
            state.stop.wait(retry_s)


router = APIRouter(prefix="/v1")


@router.get("/health", response_model=Health)
def health(request: Request):
    state: State = request.app.state.geolife
    h = Health(status="ok", model_loaded=state.model is not None, data_available=state.store.ping())
    if not (h.model_loaded and h.data_available):
        h.status = "unavailable"
        return JSONResponse(status_code=503, content=h.model_dump())
    return h


@router.post("/users/{user_id}/predictions", response_model=UserPrediction)
def predict(request: Request, user_id: Annotated[int, Path(ge=0)],
            start: Annotated[str | None, Query()] = None, end: Annotated[str | None, Query()] = None):
    result, _ = predict_and_store(request.app.state.geolife, user_id, start, end, source="sync")
    return result


def predict_and_store(state: State, user_id: int, start: str | None = None, end: str | None = None, *,
                      source: str) -> tuple[dict, StoredPrediction | None]:
    """Chạy model cho user; không có `start` / `end` thì ghi kết quả vào bảng với `source`.

    Trả kết quả và item đã ghi (None: có khoảng thời gian, không cấu hình bảng, hoặc ghi lỗi).
    """
    if state.model is None:
        raise ApiError(503, "model_unavailable", "model is loading")
    result = predict_user(state.store, state.model, user_id, start, end, monitor=state.monitor, source=source)
    if start is not None or end is not None or state.predictions is None:
        return result, None
    try:
        return result, state.predictions.record(result, source=source, now=datetime.now(UTC))
    except PredictionsUnavailable:
        log.warning("cannot store %s result of user %s", source, user_id, exc_info=True)
        return result, None


def _job_state(request: Request) -> State:
    state: State = request.app.state.geolife
    if state.jobs is None or state.queue is None:
        raise ApiError(503, "jobs_unavailable", "async jobs are not configured")
    return state


@router.post("/users/{user_id}/prediction-jobs", status_code=202)
def submit_job(request: Request, user_id: Annotated[int, Path(ge=0)],
               start: Annotated[str | None, Query()] = None, end: Annotated[str | None, Query()] = None):
    state = _job_state(request)
    # lỗi của request trả ngay, không đi vào hàng đợi
    check_request(state.store, user_id, start, end)
    job = jobs_lib.new_job(user_id, start, end, datetime.now(UTC), state.job_ttl_days)
    try:
        state.jobs.create(job)
    except jobs_lib.JobsUnavailable:
        log.exception("cannot create job for user %s", user_id)
        raise ApiError(503, "jobs_unavailable", "job store is unavailable") from None
    try:
        state.queue.send(job["job_id"])
    except jobs_lib.JobsUnavailable:
        # job đã ghi nhưng không có message: đánh dấu failed để client poll không chờ mãi ở queued
        log.exception("cannot enqueue job %s", job["job_id"])
        error = {"code": "jobs_unavailable", "message": "job queue is unavailable"}
        try:
            state.jobs.fail_queued(job["job_id"], datetime.now(UTC), error)
        except jobs_lib.JobsUnavailable:
            log.exception("cannot mark job %s failed", job["job_id"])
        raise ApiError(503, **error) from None
    log.info("job %s queued for user %s", job["job_id"], user_id, extra={"jobId": job["job_id"], "userId": user_id})
    return JSONResponse(status_code=202, content=jobs_lib.view(job),
                        headers={"Location": f"{router.prefix}/jobs/{job['job_id']}"})


@router.get("/jobs/{job_id}")
def get_job(request: Request, job_id: Annotated[UUID, Path()]):
    state = _job_state(request)
    try:
        job = state.jobs.get(str(job_id))
    except jobs_lib.JobsUnavailable:
        log.exception("cannot read job %s", job_id)
        raise ApiError(503, "jobs_unavailable", "job store is unavailable") from None
    if job is None:
        raise ApiError(404, "job_not_found", f"job {job_id} not found")
    headers = {}
    if job["status"] in ("queued", "running"):
        # gợi ý lúc nên đọc lại: lúc lần thử sau được giao nếu đang chờ thử lại, không thì sau 1 giây
        wait = 1
        if "next_retry_at" in job:
            wait = max(1, math.ceil((jobs_lib.parse_iso_ms(job["next_retry_at"]) - datetime.now(UTC)).total_seconds()))
        headers["Retry-After"] = str(wait)
    return JSONResponse(content=jobs_lib.view(job), headers=headers)


def create_app(store: PointStore | None = None, settings: Settings | None = None,
               state: State | None = None) -> FastAPI:
    """App với `state` dựng sẵn (Lambda, test), hoặc tự dựng trong lifespan (uvicorn).

    - Có `state`: gắn ngay vào app, không cần lifespan (Mangum chạy với `lifespan="off"`).
    - Không có `state`: lifespan dựng nguồn điểm (`store`, mặc định theo `POINTS_URI`) và nạp model ở thread nền.
      Chạy ở local: `uvicorn --factory geolife_api.app.main:create_app` (`make api`).
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        s = settings or Settings()
        st = State.from_settings(s, store)
        app.state.geolife = st
        threading.Thread(target=_load_model_forever, args=(st, s.model_uri, s.model_retry_s), daemon=True).start()
        yield
        st.stop.set()

    app = FastAPI(title="GeoLife Home/Office API", lifespan=lifespan if state is None else None)
    if state is not None:
        app.state.geolife = state
    app.include_router(router)
    add_handlers(app)

    spec_path = settings.openapi_path if settings else Settings.model_fields["openapi_path"].default
    if spec_path.exists():   # /docs hiển thị đúng contract thay vì schema FastAPI tự sinh
        spec = yaml.safe_load(spec_path.read_text())
        app.openapi = lambda: spec
    return app

