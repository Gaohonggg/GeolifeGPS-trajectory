"""Cấu hình API từ biến môi trường (tên trường viết hoa)."""
from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# gốc repo
APP_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(protected_namespaces=())

    model_uri: str                # models:/<catalog.schema.model>/<version> hoặc s3://…/v=<n>/model
    points_uri: str               # s3://…/data/serving/v_<n> hoặc thư mục local cùng bố cục (geolife_ops.export_points)
    model_retry_s: float = 5.0    # chờ giữa các lần thử nạp model
    # Lambda: pha init chờ model tối đa chừng này giây kể từ lúc import handler. Trần của pha init là 10 giây, trong đó
    # ~0,3 giây đã dùng trước khi import (khởi động Python, awslambdaric); phần dư còn lại cho dao động giữa các lần init.
    init_budget_s: float = 8.5
    openapi_path: Path = APP_ROOT / "docs" / "openapi.yaml"

    # Job bất đồng bộ (geolife_api.jobs.store). Thiếu bảng hoặc hàng đợi thì endpoint job trả 503 jobs_unavailable.
    jobs_table: str | None = None
    jobs_queue_url: str | None = None
    job_ttl_days: float = 7.0       # DynamoDB xoá job sau chừng này ngày kể từ lúc gửi (cột TTL)
    # Worker: số lần nhận message tối đa, bằng maxReceiveCount của hàng đợi; lần cuối vẫn lỗi tạm thời thì job failed.
    job_max_receives: int = 3
    job_retry_delay_s: float = 30.0  # lần thử thứ n sau lỗi tạm thời chờ n × chừng này giây
    # Job running quá chừng này giây thì coi worker đã dừng và cho claim lại; phải lớn hơn timeout của worker.
    job_stale_s: float = 150.0

    # Kết quả lưu sẵn (geolife_api.precompute). Thiếu bảng thì endpoint sync không ghi kết quả; worker cần thêm hàng đợi
    # tính sẵn để chạy nhánh tính sẵn.
    predictions_table: str | None = None
    predictions_ttl_days: float = 7.0   # item hết hạn sau chừng này ngày kể từ lúc tính (cột TTL expires_at)
    precompute_queue_url: str | None = None
