"""API dự đoán home / office cho một user (contract: docs/openapi.yaml), chạy trên AWS Lambda.

Package này là toàn bộ code trong image; công cụ chạy ở máy dev nằm ở `geolife_ops`.

- `app`: app FastAPI và logic dự đoán (cấu hình, model, nguồn điểm GPS, lỗi, schema).
- `jobs`: job dự đoán bất đồng bộ (bảng và hàng đợi job, worker).
- `precompute`: kết quả lưu sẵn (bảng kết quả, lần chạy tính sẵn, endpoint đọc chạy trên function riêng).
- `monitoring`: dòng log dự đoán kèm metric EMF; job drift.
- `lambda_handlers`: handler của function `api` và `worker`; handler của reader và dispatcher ở `precompute.handlers`.
"""
