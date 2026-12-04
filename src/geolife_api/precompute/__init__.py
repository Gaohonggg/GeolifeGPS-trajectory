"""Kết quả dự đoán lưu sẵn: tính trước cho một nhóm user, client đọc lại thay vì chạy model.

- `store`: bảng DynamoDB, mỗi user một item chứa kết quả gần nhất; kiểm item còn dùng được hay không.
- `queue`: message của lần chạy (mỗi user một message) và hàng đợi SQS.
- `dispatch`: chọn nhóm user từ manifest của bản dữ liệu, gửi message.
- `worker`: chạy model cho một message, ghi kết quả vào bảng.
- `reader`: app FastAPI của endpoint đọc `GET /v1/users/{id}/prediction`.
- `handlers`: handler Lambda của function dispatcher và reader.

`store`, `queue`, `dispatch`, `reader`, `handlers` không import pandas / pyarrow / mlflow, để function reader và
dispatcher khởi động nhanh với RAM nhỏ; `worker` chạy trong function worker, nơi model đã được nạp.
"""
