"""Công cụ chạy ở máy dev cho bản triển khai trên AWS; không nằm trong image, không đóng gói vào model.

- `export_points`: dựng điểm GPS theo user (`data/serving/v_1/`) từ preprocess và upload lên S3.
- `drift_scenarios`: dựng `data/serving/v_2/` = `v_1` + user mô phỏng drift.
- `drift_baseline`: dựng baseline drift của một model version từ log dự đoán và ghi lên S3.
"""
