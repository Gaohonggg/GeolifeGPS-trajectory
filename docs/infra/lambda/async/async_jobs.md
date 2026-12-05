# Job dự đoán bất đồng bộ: SQS, worker Lambda, DynamoDB

Endpoint sync chạy model trong request: client giữ kết nối tới khi có kết quả, và API Gateway cắt ở 30 giây. Endpoint job nhận job rồi trả `202` ngay; model chạy ở worker, client đọc kết quả sau. Contract: [`openapi.yaml`](../../../openapi.yaml). Code: [`src/geolife_api/jobs/`](../../../../src/geolife_api/jobs). Hạ tầng: [`infra/app/async.tf`](../../../../infra/app/async.tf).

## 1. Luồng

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant A as geolife-api:live
  participant D as DynamoDB geolife-jobs
  participant Q as SQS geolife-jobs
  participant W as geolife-worker:live
  participant S as S3

  C->>A: POST /v1/users/83/prediction-jobs
  A->>S: HEAD file điểm của user (404 → không tạo job)
  A->>D: PutItem queued
  A->>Q: SendMessage {"job_id"}
  A-->>C: 202, job_id, Location: /v1/jobs/<id>
  Q->>W: event source mapping (long polling), batch 1
  W->>D: claim có điều kiện: queued → running, stage = waiting_model
  W->>D: stage = reading_points
  W->>S: đọc điểm
  W->>D: stage = predicting
  W->>W: model.predict
  W->>D: succeeded + result
  W-->>Q: batchItemFailures rỗng → Lambda xoá message
  loop tới khi succeeded / failed
    C->>A: GET /v1/jobs/<id>
    A->>D: GetItem (ConsistentRead)
    A-->>C: 200 job (Retry-After khi chưa xong)
  end
```

- **API kiểm trước khi nhận job:** `400` (tham số) và `404 user_not_found` trả ngay, không tạo job. `no_points` chỉ biết khi đã đọc điểm, nên job đó kết thúc ở `failed`.
- **API không cần model để nhận job:** lúc model đang nạp, sync trả `503 model_unavailable` nhưng endpoint job vẫn trả `202`.
- **Cùng kết quả với sync:** worker gọi đúng `service.predict_user` trên cùng nguồn điểm. Kết quả lưu dạng chuỗi JSON để giữ nguyên số thực.
- **Model chọn lúc worker nhận job** (canary): [`deploy_strategies.md`](../release/deploy_strategies.md) mục 2.

## 2. Chọn thành phần

| Việc | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Hàng đợi | SQS + event source mapping | Lambda async invoke, Step Functions | Thấy độ sâu hàng đợi, số lần thử, DLQ; không chạy gì khi rỗng. Lambda async không xem được độ sâu và chỉ thử lại 2 lần; Step Functions thừa cho một bước |
| Trạng thái job | DynamoDB on-demand | Object JSON trên S3 | Đọc / ghi theo khoá vài ms; ghi có điều kiện chặn xử lý trùng; TTL tự xoá; không tính tiền khi rảnh |
| Worker | Function riêng, cùng image | Dùng chung function API | Timeout, concurrency và quyền riêng; job dồn không chiếm concurrency của API |
| Lấy kết quả | Client poll `GET /v1/jobs/{id}` | Webhook, WebSocket | Client không phải giữ endpoint; đủ cho job vài giây |

## 3. Trạng thái

```mermaid
stateDiagram-v2
  direction LR
  [*] --> queued: API tạo job
  queued --> running: claim (attempts + 1)
  running --> succeeded: finish
  running --> failed: finish (lỗi của input, hoặc hết lần thử)
  running --> queued: requeue (lỗi tạm thời, còn lần thử)
  queued --> failed: fail_abandoned (lần nhận dư, worker_crashed)
  running --> failed: fail_abandoned
  succeeded --> [*]
  failed --> [*]
```

Trong lúc `running`, `stage` là bước đang chạy (`waiting_model` → `reading_points` → `predicting`) và `stage_started_at` là lúc bắt đầu. Sau lỗi tạm thời, job giữ `error` (kèm `stage`) và `next_retry_at`; lần claim sau xoá cả hai.

**Mọi lần ghi của worker đều có điều kiện**, vì SQS giao message *ít nhất một lần* và message hiện lại khi worker chạy quá visibility timeout:

| Bước | Điều kiện (`ConditionExpression`) |
| --- | --- |
| Tạo `queued` (API) | `job_id` chưa tồn tại |
| `claim` | `status = queued`, hoặc `running` và `started_at` cũ hơn `JOB_STALE_S` (120 s) |
| `set_stage`, `finish`, `requeue` | `status = running` và `attempts` bằng số của lần claim |
| `fail_abandoned` (lần nhận dư) | `attempts` như lúc đọc, và `queued` hoặc `running` cũ hơn 120 s |
| `fail_queued` (API không gửi được message) | `status = queued` |

`claim` thành công một lần cho mỗi lần chạy, nên message trùng không chạy lại model. Điều kiện `attempts` chặn một worker bị coi là đã dừng ghi đè tiến độ hay kết quả của lần chạy sau.

| Thuộc tính của item | Ghi chú |
| --- | --- |
| `job_id` | Khoá chính, UUID v4 |
| `status`, `attempts`, `stage`, `stage_started_at`, `next_retry_at` | Trạng thái và tiến độ |
| `user_id`, `start`, `end` | Tham số của request |
| `created_at`, `started_at`, `finished_at` | ISO 8601 độ dài cố định, so sánh chuỗi đúng thứ tự thời gian |
| `model_version` | Registry version của lần chạy gần nhất |
| `result`, `error` | Chuỗi JSON |
| `expires_at` | Epoch giây, `created_at` + 7 ngày; cột TTL |

## 4. Lỗi và thử lại

| Trường hợp | Job | Message |
| --- | --- | --- |
| Thành công | `succeeded` | Xoá |
| Lỗi của input (`no_points`, `user_not_found`) | `failed` ngay | Xoá |
| Lỗi tạm thời, lần nhận n < 3 (S3, model chưa nạp, exception lạ) | Về `queued` + `error` + `next_retry_at` | Hiện lại sau `n × 30` s |
| Lỗi tạm thời ở lần nhận thứ 3 | `failed` với mã lỗi cuối | Lần nhận thứ 4 không chạy model, rồi vào DLQ |
| Worker bị dừng (timeout, hết RAM), còn lần chạy | Ở `running` | Hiện lại sau visibility timeout (540 s); lần sau claim lại vì đã quá 120 s |
| Worker bị dừng ở cả 3 lần | Lần nhận thứ 4: `failed`, `worker_crashed` kèm `stage` cuối | Vào DLQ |
| Message trùng, job đã xong hoặc không tồn tại | Không đổi | Xoá |
| Body sai định dạng | | Vào DLQ sau 3 lần nhận |

Worker báo message cần giao lại bằng `batchItemFailures` (`ReportBatchItemFailures`), không raise exception: raise thì cả batch bị coi là lỗi.

**Lần nhận dư.** Hàng đợi cho nhận 4 lần trong khi worker chỉ chạy 3 lần. Lần thứ 4 không chạy model mà ghi `worker_crashed` nếu không lần chạy nào ghi được kết quả; không có lần này thì job của worker bị dừng 3 lần sẽ kẹt ở `running` tới khi hết hạn.

## 5. Cấu hình

| Giá trị | Mặc định | Biến | Vì sao |
| --- | --- | --- | --- |
| Timeout của worker | 90 s | `worker_timeout` | User lớn nhất chạy ~4,6 s khi ấm; job đầu tiên ngay sau khi đổi image mất 42,7 s (gồm init lại). Thấp hơn thì worker bị dừng được phát hiện sớm hơn |
| Visibility timeout | 540 s | `6 × worker_timeout` | Khuyến nghị của AWS khi Lambda đọc SQS: message không hiện lại trong lúc worker còn chạy |
| Số lần chạy / `maxReceiveCount` | 3 / 4 | `job_max_receives` | Lần nhận dư ghi `worker_crashed` |
| Chờ giữa các lần thử | 30, 60 s | `job_retry_delay_s` | Lỗi tạm thời của S3 / model thường hết sau vài chục giây |
| Claim lại sau | 120 s | `worker_timeout + 30` | Lớn hơn timeout: lần chạy cũ chắc chắn đã dừng |
| `batch_size` | 1 | | Lỗi của job này không làm job khác phải giao lại |
| `maximum_concurrency` | 10 | `worker_max_concurrency` | Dưới reserved concurrency của API (30): tải dồn thì job xếp hàng thay vì chiếm concurrency |
| RAM của worker | 2 048 MB | `worker_memory` | Như function API ([`sizing.md`](../serving/sizing.md)) |
| Giữ message | 4 ngày, DLQ 14 ngày | `async.tf` | Message gửi lúc `make aws-pause` còn nằm lại |
| TTL của job | 7 ngày | `job_ttl_days` | |

Hàng đợi tính sẵn ([`precompute.md`](../precompute/precompute.md)) dùng cùng worker với event source mapping riêng (tối đa 5).
