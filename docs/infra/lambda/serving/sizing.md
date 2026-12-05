# Cỡ function: RAM và pha init

Lambda cấp RAM cố định (128–10 240 MB) và vCPU theo tỉ lệ RAM (1 769 MB ứng với 1 vCPU). Một environment xử lý một request tại một thời điểm, nên RAM chỉ cần chứa **một** request lớn nhất. Request vượt RAM thì environment bị dừng và client nhận `500` của API Gateway, không theo contract.

Đo trên function `geolife-api` (arm64) bằng [`measure_aws/measure_lambda_latency.py`](../../../../measure_aws/measure_lambda_latency.py), ba user đại diện theo số điểm: 83 (trung vị, 35 nghìn điểm), 14 (phân vị 90, 388 nghìn), 153 (lớn nhất, 2,16 triệu, file 61 MB).

## 1. Pha init

```
giây:          0        3,3                    8,8   (trần 10)
luồng chính:   [Python][import API][app][ chờ thread tới hạn ]|──► kết thúc init
thread nền:                     [tải][ nạp model ][chạy thử]────────►┐
request đầu:                                                  chờ phần còn lại ──► dự đoán
```

| Phần | Thời gian trên Lambda |
| --- | --- |
| Import thư viện của API (FastAPI, MLflow, pyarrow, pandas, boto3) | 2,2–4,1 s |
| Tải model từ S3 | 0,8–1,2 s |
| Nạp model: import code thuật toán, unpickle | 3,1–5,3 s |
| Chạy thử | 0,6–1,0 s |
| **Tổng khi chạy tuần tự** | **7–12 s**, sát hoặc quá trần 10 s của pha init |

- Thêm RAM không làm init nhanh hơn: 1 769 / 2 048 / 3 008 MB cho cùng thời gian, vì import chạy một luồng và phần lớn là đọc file thư viện từ image.
- Init quá trần thì Lambda chạy lại init trong request đầu: client chờ 17–18 s; lần đầu chạy một image mới, lần init lại vượt 29 s và request nhận `503`.
- Cùng một cấu hình, một lần đo có 3/6 environment quá trần, lần sau 0/6: không mức RAM nào tránh chắc chắn được.

**Quyết định: init có hạn giờ.** Model nạp ở thread nền; pha init dừng chờ ở 8,5 s kể từ lúc import handler, phần còn lại chuyển sang request đầu ([`knowledges.md`](../knowledges.md) mục 20). Sau thay đổi: không environment nào quá trần, kể cả lần đầu chạy image mới; `initDurationMs` 8,45–8,88 s; request đầu chờ model thêm 0,5–3,2 s; client chờ 9–13 s cho request đầu thay vì 17–18 s.

## 2. Thời gian và RAM của một request

| User | Lambda `durationMs` | RAM tối đa |
| --- | --- | --- |
| 83 | 0,2–0,3 s | ~650 MB |
| 14 | 0,7–0,9 s | ~780 MB |
| 153 | 4,1–4,7 s | 1,4–1,5 GB |

Ba mức RAM cho cùng thời gian request: model chạy một nhân, và từ 1 769 MB Lambda đã cấp đủ một vCPU. Dưới tải nặng liên tục (environment phục vụ liền nhiều user lớn), RAM của một lần gọi lên tới 1,83 GB.

## 3. Kết luận

| | |
| --- | --- |
| **RAM của `geolife-api` và `geolife-worker`** | **2 048 MB** |
| Lý do | Request lớn nhất dùng 1,5 GB, tới 1,83 GB dưới tải nặng; 1 769 MB không đủ dư |
| Không chọn cao hơn | 3 008 MB không làm request hay pha init nhanh hơn, nhưng tăng chi phí GB-giây khoảng 47% |
| **`INIT_BUDGET_S`** | **8,5 s**: cộng ~0,3 s khởi động trước khi import là ~8,8 s, dư hơn 1 s so với trần 10 s |
| Cold start | 9–13 s cho request đầu của environment mới; giảm thêm thì xem [`knowledges.md`](../knowledges.md) mục 21 |
