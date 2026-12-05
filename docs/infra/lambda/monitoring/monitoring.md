# Monitoring: log dự đoán, metric, dashboard, alarm

Phần lớn tín hiệu của API có sẵn từ dịch vụ AWS; phần riêng của model (input nào, output gì, chạy bao lâu) do app phát qua một dòng log mỗi dự đoán. Hạ tầng: [`infra/app/observability.tf`](../../../../infra/app/observability.tf). Chi tiết phép đo: [`measure_aws/monitoring.ipynb`](../../../../measure_aws/monitoring.ipynb).

## 1. Kiến trúc

```mermaid
flowchart LR
  subgraph fns["Function"]
    api["geolife-api"]
    wk["geolife-worker"]
    rd["geolife-reader"]
  end
  apigw{{"API Gateway"}} -->|"Count, Latency, 4xx, 5xx"| cwm[("CloudWatch Metrics")]
  fns -->|"Invocations, Errors, Throttles, Duration<br/>theo ExecutedVersion"| cwm
  sqs[["SQS + DLQ"]] -->|"độ sâu, tuổi message"| cwm
  api & wk -->|"dòng log prediction<br/>+ khối _aws (EMF)"| logs[("CloudWatch Logs")]
  rd -->|"dòng log stored_lookup"| logs
  logs -->|"CloudWatch tách metric từ EMF"| cwm
  cwm --> dash["Dashboard geolife"]
  logs -->|"Logs Insights"| dash
  cwm --> alarm{{"Alarm"}} --> sns["SNS geolife-alerts → email"]
  logs -->|"FilterLogEvents mỗi phút"| drift["geolife-drift"] -->|"DriftPSI"| cwm
```

| Tín hiệu | Nguồn |
| --- | --- |
| Latency, traffic, lỗi | `AWS/ApiGateway`: `Count`, `Latency`, `4xx`, `5xx` |
| Lỗi function, sức chứa | `AWS/Lambda`: `Errors`, `Throttles`, `Duration`, `ConcurrentExecutions`, theo alias và `ExecutedVersion` |
| Hàng đợi | `AWS/SQS`: message chờ, đang xử lý, tuổi message cũ nhất, DLQ |
| Model | `Geolife` (app phát): `RequestMs`, `S3ReadMs`, `InferenceMs`, `SummaryMs`, `NPoints`, `ColdStart`, `HomeAbstain`, `OfficeAbstain`, `HomeConfidence`, `OfficeConfidence`; dimension `Function`, `ModelVersion` |

## 2. Dòng log dự đoán

Mỗi lần dự đoán thành công (sync, tính khi đọc trượt, job, tính sẵn) ghi đúng một dòng JSON `event = "prediction"` ([`prediction_log.py`](../../../../src/geolife_api/monitoring/prediction_log.py)). Request lỗi không có dòng này; lỗi của chúng nằm trong metric của API Gateway và Lambda.

| Nhóm trường | Trường |
| --- | --- |
| Định danh | `source` (`sync` \| `read_miss` \| `job` \| `precompute`), `userId`, `Function`, `ModelVersion`, `algorithm`, `lambdaVersion` |
| Tóm tắt input | `inputNPoints`, `inputNDays`, `inputMedianDtS`, `inputNightFrac` (tỉ lệ điểm trong [22h, 6h) local), `inputRogKm` (bán kính hồi chuyển) |
| Output | `homeAbstainReason`, `officeAbstainReason`, `HomeAbstain`, `OfficeAbstain`, `HomeConfidence`, `OfficeConfidence` |
| Thời gian | `RequestMs`, `S3ReadMs`, `InferenceMs`, `SummaryMs`, `ColdStart` |

Tóm tắt input không phụ thuộc model, để hai model version so được trên cùng thang; nó tính trên đúng các điểm model đã chạy và tốn dưới 10% thời gian request.

**Metric từ cùng dòng log (EMF).** Dòng log có thêm khối `_aws` theo Embedded Metric Format: namespace, dimension, tên các trường là metric. CloudWatch đọc khối này khi nhận log và tạo metric, nên app không gọi `PutMetricData`. Function dùng định dạng log JSON, nên một lời gọi `log.info(..., extra=...)` là đủ cho một document EMF.

```json
{"event": "prediction", "source": "sync", "userId": 83, "Function": "api", "ModelVersion": "1",
 "inputNPoints": 34960, "inputNightFrac": 0.4617, "RequestMs": 267.4, "S3ReadMs": 104.0, "InferenceMs": 121.8,
 "HomeAbstain": 0, "HomeConfidence": 0.45,
 "_aws": {"CloudWatchMetrics": [{"Namespace": "Geolife", "Dimensions": [["Function", "ModelVersion"]],
   "Metrics": [{"Name": "RequestMs", "Unit": "Milliseconds"}, "..."]}]}}
```

**Chỉ hai dimension.** Mỗi tổ hợp giá trị dimension là một metric riêng và tính tiền riêng. Theo user hay theo lý do abstain thì đọc từ log bằng Logs Insights.

**Độ trễ.** Log và metric đọc được sau 10–15 giây; mốc của dòng log JSON chỉ chính xác tới giây. Vì vậy truy vấn theo cửa sổ thời gian (job drift) kết thúc cửa sổ ít nhất 1 phút trước lúc truy vấn.

## 3. Dashboard `geolife`

| Hàng | Widget |
| --- | --- |
| 1 | Request, 4xx, 5xx; latency p50 / p95 / p99 của HTTP API; `RequestMs` p95 theo model version |
| 2 | Concurrency, throttle, lỗi function, cold start; hàng đợi job |
| 3 | `NPoints`; tỉ lệ abstain và confidence theo model version |
| 4 | Drift theo model version; trạng thái alarm |
| 5 | Kết quả lưu sẵn: số lần đọc theo `outcome`; `Duration`, `Invocations` của reader; hàng đợi tính sẵn |

Metric của app dùng `SEARCH` theo dimension, nên model version mới (canary) tự hiện. Ví dụ khi bơm tải nhóm user nặng: `dbscan` (v3) có `RequestMs` p95 gấp đôi `stay_point` (v1), thấy ngay trên dashboard.

![Thời gian dự đoán theo model version](../images/monitoring_request_ms.png)

## 4. Alarm

Mọi alarm gửi email qua SNS khi sang ALARM và khi về OK. Chu kỳ 60 giây; "M trong N chu kỳ" để một phút lẻ không gây báo động; không có request thì không có datapoint, coi là bình thường (`notBreaching`).

| Alarm | Điều kiện | Vì sao ngưỡng này |
| --- | --- | --- |
| `geolife-api-latency-p95` | p95 `Latency` > 10 000 ms ở 3 trong 5 phút | p95 khi ấm ~2 s, user nặng nhất 4–7 s, timeout 30 s |
| `geolife-api-5xx-rate` | `5xx / Count` > 1% ở 2 trong 3 phút, phút có từ 5 request | 5xx không thuộc contract khi bình thường; 5 request để 1 lỗi trên 2 request không thành 50% |
| `geolife-{api,worker,reader}-throttles` | `Throttles` > 0 | Request bị từ chối mà không chạy code |
| `geolife-{api,worker,reader,drift,dispatch}-errors` | `Errors` > 0 | Exception không bắt, timeout, hết RAM; lỗi theo contract không tính |
| `geolife-jobs-oldest-age` | Message cũ nhất > 600 s, 2 phút liền | Job nặng nhất chạy dưới 10 s |
| `geolife-jobs-dlq`, `geolife-precompute-dlq` | DLQ có message | Message đã hết lần thử |
| `geolife-drift-psi` | `DriftPSI` > 0,2 ([`drift.md`](drift.md)) | Quy ước PSI: trên 0,2 là đổi đáng kể |

**Thời gian phát hiện** (đo bằng `make aws-pause` giữa lúc có tải): alarm throttle gửi email sau 32 s, alarm 5xx sau gần 2 phút (cần 2 trong 3 chu kỳ). Về OK chậm hơn chuyển ALARM, vì mọi chu kỳ trong cửa sổ phải hết vượt ngưỡng.

## 5. Giới hạn

- Metric của app chỉ có khi có dự đoán thành công.
- EMF đi qua CloudWatch Logs nên metric trễ 10–15 s; alarm cần nhanh hơn thì dùng metric có sẵn của dịch vụ.
- Latency p95 tính trên mọi request, gồm cả cold start và lỗi nhanh.
- Email là kênh duy nhất; rollback canary vẫn làm tay.
- Alarm báo hệ thống chậm, lỗi, hết sức chứa; không báo model đúng hay sai.

## 6. Chi phí

| Mục | USD / tháng |
| --- | --- |
| Metric riêng: 10 tên × mỗi tổ hợp (`Function`, `ModelVersion`) đang có dữ liệu | 0,30 mỗi metric; ~9 với 3 tổ hợp |
| Metric mà alarm đọc | 0,10 mỗi metric |
| Dashboard | 3 |
| Dòng log dự đoán (~1,2 KB) | ~0,83 mỗi 1 triệu dự đoán |

Metric riêng là phần lớn nhất và tăng theo số model version đang chạy, nên giữ hai dimension và thêm metric riêng chỉ khi cần alarm hoặc biểu đồ liên tục trên nó.
