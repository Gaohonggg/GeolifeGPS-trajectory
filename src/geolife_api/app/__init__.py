"""App FastAPI và logic dự đoán.

- `config`: cấu hình từ biến môi trường.
- `model`: nạp model (MLflow registry hoặc bản phát hành trên S3), chuyển output sang response.
- `service`: logic dự đoán, không phụ thuộc HTTP; interface nguồn điểm GPS (`PointStore`).
- `points`: `S3PointStore`, đọc điểm theo user trên S3 hoặc thư mục local.
- `errors`, `schemas`, `main`: phần HTTP.
"""
