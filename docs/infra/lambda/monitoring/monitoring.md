# Monitoring: log dự đoán, metric, dashboard, alarm

Trang này mô tả cách API được theo dõi trên AWS: mỗi dự đoán ghi gì, metric nào có sẵn và metric nào do app phát, dashboard đọc gì, alarm nào gửi email và vì sao chọn ngưỡng đó. Số đo lấy trên stack `app` đang chạy bằng notebook [`measure_aws/monitoring.ipynb`](../../../../measure_aws/monitoring.ipynb); bảng và hình dưới đây lấy từ notebook đó.

## 1. Nguồn dữ liệu

Bốn tín hiệu cần theo dõi ở một API là latency (bao lâu), traffic (bao nhiêu request), errors (bao nhiêu lỗi) và saturation (còn bao nhiêu sức chứa). Ba tín hiệu đầu và phần lớn tín hiệu thứ tư có sẵn từ dịch vụ của AWS; phần riêng của model (input nào, output gì) phải do app phát.

| Nguồn | Metric | Có sẵn hay app phát |
| --- | --- | --- |
| API Gateway (`AWS/ApiGateway`) | `Count`, `Latency`, `IntegrationLatency`, `4xx`, `5xx` | Có sẵn |
| Lambda (`AWS/Lambda`) | `Invocations`, `Errors`, `Throttles`, `Duration`, `ConcurrentExecutions`; theo alias và `ExecutedVersion` | Có sẵn |
| SQS (`AWS/SQS`) | Message đang chờ, đang xử lý, tuổi message cũ nhất; DLQ | Có sẵn |
| App (`Geolife`) | `RequestMs`, `S3ReadMs`, `InferenceMs`, `SummaryMs`, `NPoints`, `ColdStart`, `HomeAbstain`, `OfficeAbstain`, `HomeConfidence`, `OfficeConfidence`; dimension `Function` (api / worker), `ModelVersion` (registry version) | App phát qua dòng log dự đoán |

## 2. Dòng log dự đoán

Mỗi lần dự đoán thành công, ở endpoint sync cũng như ở worker (job và lần chạy tính sẵn, [`precompute.md`](../precompute/precompute.md)), ghi đúng một dòng log JSON `event = "prediction"` ([`src/geolife_api/monitoring/prediction_log.py`](../../../../src/geolife_api/monitoring/prediction_log.py)). Request lỗi (4xx, 503) không có dòng này; lỗi của chúng nằm trong metric của API Gateway và Lambda.

| Nhóm trường | Trường | Dùng cho |
| --- | --- | --- |
| Định danh | `source` (sync / job / precompute), `userId`, `Function`, `ModelVersion`, `algorithm`, `algorithmVersion`, `lambdaVersion` | Tách theo model version, theo hộp của canary |
| Tóm tắt input | `inputNPoints`, `inputNDays`, `inputMedianDtS`, `inputNightFrac`, `inputRogKm` | Theo dõi phân bố của input |
| Output | `homeAbstainReason`, `officeAbstainReason`, `HomeAbstain`, `OfficeAbstain`, `HomeConfidence`, `OfficeConfidence` | Theo dõi phân bố của output |
| Thời gian | `RequestMs`, `checkMs`, `S3ReadMs`, `InferenceMs`, `SummaryMs`, `ColdStart` | Latency theo từng phần |

Tóm tắt input không phụ thuộc model, để hai model version so được trên cùng thang:

| Trường | Cách tính |
| --- | --- |
| `inputNDays` | Số ngày local khác nhau có điểm |
| `inputMedianDtS` | Trung vị khoảng thời gian giữa hai điểm liên tiếp (giây) |
| `inputNightFrac` | Tỉ lệ điểm có giờ local trong [22h, 6h); khung cố định, không theo khung đêm của từng model |
| `inputRogKm` | Bán kính hồi chuyển quanh trung vị toạ độ (km), cùng định nghĩa ở [`eda_findings.md`](../../../eda_findings.md) mục 9 |

**Metric từ cùng dòng log.** Dòng log có thêm khối `_aws` theo Embedded Metric Format (EMF): khối này khai báo namespace, dimension và tên các trường là metric. CloudWatch đọc khối đó khi nhận log và tạo metric, nên app không gọi `PutMetricData` và không cần thêm thư viện. Function đặt định dạng log JSON; formatter JSON của runtime đưa các trường `extra` của `logging` lên cấp ngoài cùng của dòng log, nên một lời gọi `log.info(..., extra=...)` là đủ cho một document EMF.

Ví dụ một dòng (rút gọn, user 83, registry v1):

```json
{"timestamp": "2026-11-30T14:16:24Z", "level": "INFO", "message": "prediction user 83 model v1: 267 ms",
 "event": "prediction", "source": "sync", "userId": 83, "Function": "api", "ModelVersion": "1",
 "algorithm": "stay_point", "lambdaVersion": "13", "inputNPoints": 34960, "inputNDays": 29, "inputMedianDtS": 2.0,
 "inputNightFrac": 0.4617, "inputRogKm": 15.461, "RequestMs": 267.4, "S3ReadMs": 104.0, "InferenceMs": 121.8,
 "SummaryMs": 4.0, "NPoints": 34960, "ColdStart": 0, "HomeAbstain": 0, "OfficeAbstain": 0,
 "HomeConfidence": 0.45, "OfficeConfidence": 0.42,
 "_aws": {"Timestamp": "<epoch ms>", "CloudWatchMetrics": [{"Namespace": "Geolife",
   "Dimensions": [["Function", "ModelVersion"]], "Metrics": [{"Name": "RequestMs", "Unit": "Milliseconds"}, "..."]}]}}
```

**Chỉ hai dimension.** Mỗi tổ hợp giá trị dimension là một metric riêng và tính tiền riêng (mục 6, M6). Theo user hay theo lý do abstain thì đọc từ log bằng Logs Insights, không làm dimension.

### M1. Mỗi dự đoán một dòng log, metric khớp với log

**Xét:** gọi sync 3 user đại diện (83 trung vị, 14 phân vị 90, 153 lớn nhất) và một job; so số dòng log với `SampleCount` của `RequestMs` trên cùng các phút.

| `Function` | `ModelVersion` | Dòng log | `SampleCount` của `RequestMs` |
| --- | --- | --- | --- |
| api | 1 | 2 | 2 |
| api | 3 | 1 | 1 |
| worker | 1 | 1 | 1 |

| `source` | `userId` | `ModelVersion` | `lambdaVersion` | `inputNPoints` | `inputNDays` | `inputRogKm` | `RequestMs` | `S3ReadMs` | `InferenceMs` | `SummaryMs` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| sync | 83 | 1 | 13 | 34 960 | 29 | 15,5 | 281 | 84 | 138 | 4 |
| sync | 14 | 1 | 13 | 388 211 | 123 | 11,9 | 826 | 260 | 508 | 45 |
| sync | 153 | 3 | 12 | 2 156 929 | 1 252 | 2 676 | 7 016 | 1 114 | 5 597 | 248 |
| job | 83 | 1 | `$LATEST` | 34 960 | 29 | 15,5 | 269 | 103 | 111 | 4 |

**Output cho thấy:**

- Mỗi dự đoán cho đúng một dòng log và một mẫu metric, tách đúng theo `Function` và `ModelVersion`.
- Canary hiện ra trong log: request của user 153 rơi vào Lambda version 12 (registry v3, `dbscan`). Worker ghi `lambdaVersion = $LATEST` vì không có alias; registry version của nó lấy từ `MODEL_URI`.
- Trường có giá trị `None` (vd. `homeAbstainReason` khi không abstain) không có trong dòng log: formatter JSON của Lambda bỏ chúng.

### M2. Độ trễ tới khi đọc được

**Xét:** 4 request lẻ, mỗi request gửi đầu một phút mới cho một user khác nhau; đo từ lúc client nhận response tới lúc thấy dòng log trong log group, trong Logs Insights, và trong metric.

| | Nhỏ nhất | Trung vị | Lớn nhất |
| --- | --- | --- | --- |
| Dòng log trong log group | 9,2 s | 13,2 s | 14,1 s |
| Logs Insights trả dòng đó | 10,9 s | 13,2 s | 15,2 s |
| Metric trong `GetMetricData` | 10,1 s | 10,7 s | 11,4 s |

**Output cho thấy:**

- Log và metric đọc được sau 10–15 giây.
- Mốc thời gian của dòng log JSON chỉ chính xác tới giây, nên khoảng truy vấn phải lùi đầu ít nhất 1 giây; nếu không, dòng của một request vừa gửi có thể nằm ngay trước khoảng đó.

**⇒** Truy vấn log dự đoán theo cửa sổ thời gian thì cửa sổ phải kết thúc ít nhất 1 phút trước lúc truy vấn, để mọi dòng của cửa sổ đã tới. Alarm thấy một sự cố sau khoảng 10 giây cộng với chu kỳ đánh giá.

## 3. Dashboard `geolife`

Năm hàng, theo bốn tín hiệu ở mục 1, phần riêng của model và kết quả lưu sẵn ([`observability.tf`](../../../../infra/app/observability.tf)). Metric của app dùng `SEARCH` theo dimension, nên model version mới (canary) tự hiện mà không sửa dashboard.

| Hàng | Widget |
| --- | --- |
| 1 | Request, 4xx, 5xx của HTTP API; latency p50 / p95 / p99 của HTTP API; `RequestMs` p95 theo model version, sync và job |
| 2 | Concurrency và throttle của hai function; lỗi function và cold start; hàng đợi job (đang chờ, đang xử lý, DLQ, tuổi message cũ nhất) |
| 3 | `NPoints` p50 / p95; tỉ lệ abstain home / office theo model version; confidence trung vị theo model version |
| 4 | Drift theo model version (do job drift phát); trạng thái các alarm |
| 5 | Kết quả lưu sẵn: số lần đọc theo `outcome` (Logs Insights trên log của reader); `Duration` p50 / p95 và `Invocations` của reader; hàng đợi tính sẵn và DLQ |

`make aws-dashboard` in link của dashboard trên console.

### M3. Dashboard khi có tải

**Xét:** bơm tải bằng Locust ([`measure_aws/locustfile.py`](../../../../measure_aws/locustfile.py)): sync nhóm nhẹ 5 user đồng thời 2 phút (21:50–21:52), sync nhóm nặng 5 user 2 phút (21:52–21:54), job nhóm nặng 3 user 2 phút (21:54–21:56). Canary 20% sang registry v3. Kết quả: 2 068 + 349 request sync, 155 job, tất cả thành công. Các hình vẽ bằng `GetMetricWidgetImage`, cùng nguồn với dashboard.

![Request và mã lỗi](../images/monitoring_traffic.png)

![Latency của HTTP API](../images/monitoring_latency.png)

![Thời gian dự đoán theo model version](../images/monitoring_request_ms.png)

![Concurrency, throttle, hàng đợi job](../images/monitoring_saturation.png)

![Tỉ lệ abstain theo model version](../images/monitoring_model_output.png)

**Output cho thấy:**

- Request lên khoảng 1 100 mỗi phút với 5 user nhẹ; latency p95 của HTTP API lên 3,8 giây khi chuyển sang nhóm nặng. Concurrency của API đứng ở 5, của worker ở 3, bằng số user ảo; không có throttle, hàng đợi không dồn.
- Ở nhóm nặng, `RequestMs` p95 của `dbscan` (v3) khoảng 6,9 giây, gấp đôi `stay_point` (v1, 3,2 giây): metric theo `ModelVersion` cho thấy version canary chậm hơn ngay trên dashboard.
- Tỉ lệ abstain đổi theo nhóm user chứ không chỉ theo model: office abstain khoảng 0,45–0,5 với nhóm nhẹ, khoảng 0,05 với nhóm nặng; home của `stay_point` từ 0,13 xuống 0.

**⇒** Output của model phụ thuộc mạnh vào tập user đang gọi: so phân bố output của hai khoảng thời gian chỉ có nghĩa khi hai khoảng đó có cùng tập user.

### M4. Phần tóm tắt input trong request

**Xét:** `SummaryMs` so với `RequestMs` theo user (trung vị các request của user đó trong lúc bơm tải ở M3).

| Nhóm | Số điểm | `SummaryMs` | Tỉ lệ trên `RequestMs` |
| --- | --- | --- | --- |
| Nhẹ (8 user) | 31–38 nghìn | 2,9–4,5 ms | 1,5–2,5% |
| Nặng (19 user) | 388 nghìn – 2,16 triệu | 36–222 ms | 3,1–9,5% |
| User 153 | 2,16 triệu | 222 ms | 6,0% (trên 3,7 s) |

![SummaryMs so với RequestMs](../images/monitoring_summary_ms.png)

**Output cho thấy:** `SummaryMs` tăng tuyến tính theo số điểm và luôn dưới 10% thời gian request.

**⇒** Giữ tóm tắt input trong request: chi phí nhỏ, và tóm tắt tính trên đúng các điểm model đã chạy (sau khi lọc `start` / `end`).

## 4. Alarm

Mọi alarm gửi email qua SNS `geolife-alerts` khi chuyển sang ALARM và khi trở lại OK. Chu kỳ 60 giây để phát hiện sớm; điều kiện "M trong N chu kỳ" để một phút lẻ tẻ không gây báo động. Không có request thì không có datapoint: coi là bình thường (`notBreaching`), vì API không có traffic nền.

| Alarm | Điều kiện | Vì sao ngưỡng này | Khi nhận email |
| --- | --- | --- | --- |
| `geolife-api-latency-p95` | p95 `Latency` của HTTP API > 10 000 ms ở 3 trong 5 phút | p95 khi ấm khoảng 2 giây; user nặng nhất chạy 4–7 giây ([`sizing.md`](../serving/sizing.md) L2; M1); timeout của API Gateway 30 giây | Xem `RequestMs` theo model version trên dashboard: một version chậm (canary) thì giảm `canary_weight`; cả hai chậm thì xem concurrency và cold start |
| `geolife-api-5xx-rate` | `100 × 5xx / Count` > 1% ở 2 trong 3 phút; chỉ tính phút có từ 5 request | 5xx không thuộc contract khi mọi thứ bình thường; 5 request tránh để 1 lỗi trên 2 request thành 50% | Xem log lỗi của function; nếu cùng lúc với throttle thì là hết concurrency |
| `geolife-{api,worker,reader}-throttles` | `Throttles` > 0 trong 1 phút | Throttle nghĩa là request bị từ chối mà không chạy code | Đã `aws-pause`? Nếu không: tải vượt reserved concurrency (30 ở API, 20 ở reader) |
| `geolife-{api,worker,reader,drift,dispatch}-errors` | `Errors` > 0 trong 1 phút | Lỗi function là exception không bắt, timeout, hết RAM; lỗi theo contract không tính | Xem dòng `platform.report` và stack trace trong log group |
| `geolife-jobs-oldest-age` | Message cũ nhất trong hàng đợi > 600 giây, 2 phút liền | Worker chạy tối đa 10 job cùng lúc; job nặng nhất chạy dưới 10 giây | Worker đang tắt (`aws-pause`) hoặc job dồn quá sức `worker_max_concurrency` |
| `geolife-jobs-dlq` | DLQ có message | Message vào DLQ là job đã hết 3 lần thử | Đọc message và log của job đó ([`async_jobs.md`](../async/async_jobs.md)) |
| `geolife-precompute-dlq` | DLQ của hàng đợi tính sẵn có message | Message vào DLQ là user đã hết 3 lần chạy | Đọc log `event = "precompute"` của user đó ([`precompute.md`](../precompute/precompute.md) mục 5) |

`make aws-alarms` liệt kê trạng thái các alarm.

### M5. Thời gian phát hiện sự cố

**Xét:** bơm tải sync nhóm nhẹ 5 user liên tục; sau 90 giây chạy `make aws-pause` (reserved concurrency của function về 0); khi alarm đã chuyển ALARM thì `make aws-resume`. Mốc "gửi SNS" là mục `Action` trong lịch sử alarm: lúc CloudWatch publish lên SNS; email tới hộp thư sau đó.

| Sự kiện | Giờ | Sau `aws-pause` (22:01:32) | Sau `aws-resume` (22:03:30) |
| --- | --- | --- | --- |
| `geolife-api-throttles` → ALARM, gửi SNS | 22:02:03 | 32 s | |
| `geolife-api-5xx-rate` → ALARM, gửi SNS | 22:03:26 | 114 s | |
| `geolife-api-throttles` → OK, gửi SNS | 22:05:03 | | 93 s |
| `geolife-api-5xx-rate` → OK, gửi SNS | 22:06:26 | | 176 s |

| Pha | `200` | `503` |
| --- | --- | --- |
| Trước pause | 1 385 | 0 |
| Đang pause | 12 | 545 |
| Sau resume | 3 045 | 10 |

**Output cho thấy:**

- Khi API ngừng phục vụ, client nhận `503` (Lambda từ chối vì reserved concurrency 0); 12 request đang chạy dở vẫn xong. Sau resume, 10 request đầu vẫn nhận `503` trong lúc cấu hình mới có hiệu lực.
- Alarm throttle gửi thông báo sau 32 giây; alarm tỉ lệ 5xx sau gần 2 phút vì cần 2 trong 3 chu kỳ vượt ngưỡng.
- Về OK chậm hơn chuyển ALARM (93 và 176 giây): mọi chu kỳ trong cửa sổ đánh giá phải hết vượt ngưỡng.

**⇒** API ngừng phục vụ thì khoảng nửa phút sau có email. Alarm 5xx chậm hơn nhưng bắt được cả lỗi không do throttle.

## 5. Giới hạn

- **Metric của app chỉ có khi có dự đoán thành công.** Request lỗi không ghi dòng `prediction`; lỗi của chúng đọc từ metric của API Gateway và Lambda.
- **EMF đi qua CloudWatch Logs:** metric xuất hiện sau 10–15 giây (M2). Alarm cần phản ứng nhanh hơn thì phải dùng metric có sẵn của dịch vụ.
- **Latency p95 tính trên mọi request**, gồm cả request lỗi nhanh và cold start. Với tải thấp, vài request chậm của user lớn đủ đẩy p95; ngưỡng 10 giây để chừa chỗ cho trường hợp đó.
- **Email là kênh duy nhất**, không có on-call hay tự động khắc phục; rollback canary vẫn làm tay ([`deploy_strategies.md`](../release/deploy_strategies.md)).
- **Alarm không biết model đúng hay sai:** chúng báo hệ thống chậm, lỗi, hết sức chứa; không báo khi phân bố input / output đổi.

## 6. Chi phí

### M6. Phần chi phí do monitoring thêm vào

**Xét:** giá của `ap-southeast-1` lấy từ AWS Price List API; số metric đếm bằng `ListMetrics` sau lần bơm tải ở M3.

| Mục | Số lượng | Giá | USD / tháng |
| --- | --- | --- | --- |
| Metric riêng (namespace `Geolife`) | 30 = 10 tên × 3 tổ hợp dimension (api v1, api v3, worker v1) | 0,30 USD / metric / tháng | 9,00 nếu cả 30 có dữ liệu suốt tháng |
| Metric mà alarm đọc | 9 (8 alarm, alarm tỉ lệ 5xx đọc 2) | 0,10 USD / metric / tháng | 0,90 |
| Dashboard | 1 | 3 USD / tháng | 3,00 |
| Dòng log dự đoán | 1 270 byte mỗi dòng; 1,18 GB mỗi 1 triệu dự đoán | 0,70 USD / GB nạp | 0,83 mỗi 1 triệu dự đoán |

**Output cho thấy:**

- Metric riêng là phần lớn nhất, và tăng theo số model version đang chạy: mỗi registry version mới trên API thêm 10 metric.
- Dòng log dự đoán rẻ so với metric ở lưu lượng của dự án.

**⇒** Giữ hai dimension; theo user hay theo lý do abstain thì đọc từ log. Thêm metric riêng chỉ khi cần alarm hoặc biểu đồ liên tục trên nó.

Kết quả lưu sẵn thêm 4 alarm (0,40 USD/tháng) và không thêm metric riêng: tỉ lệ đọc được lấy từ log của reader, và dòng log dự đoán của lần chạy tính sẵn dùng các tổ hợp (`Function = worker`, `ModelVersion`) mà job đã có ([`precompute.md`](../precompute/precompute.md) P4).
