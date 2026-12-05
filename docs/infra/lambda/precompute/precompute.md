# Kết quả lưu sẵn: tính trước, đọc theo khoá, tính khi trượt

Khi mở app, client gọi `GET /v1/users/{userId}/prediction` và luôn nhận kết quả trên toàn bộ điểm của user. Server trả kết quả đã lưu nếu còn dùng được (một `GetItem`, không chạy model). Không có thì server tính ngay trong lần gọi đó và lưu lại cho lần sau. Kết quả được lưu từ hai nguồn: lần chạy tính sẵn cho một nhóm user, và các lần tính khi đọc trượt hoặc gọi sync.

Contract: `getStoredPrediction` trong [`openapi.yaml`](../../../openapi.yaml). Code: [`src/geolife_api/precompute/`](../../../../src/geolife_api/precompute). Hạ tầng: [`infra/app/precompute.tf`](../../../../infra/app/precompute.tf).

## 1. Kiến trúc

```mermaid
flowchart LR
  client(["Client"]) -->|"GET /v1/users/{id}/prediction"| apigw{{"API Gateway"}}
  apigw -->|"route riêng"| reader["geolife-reader:live<br/>256 MB, không nạp model"]
  reader -->|"GetItem"| table[("DynamoDB<br/>geolife-predictions")]
  reader -->|"trượt: Invoke {kind: compute}"| api["geolife-api:live<br/>2 048 MB, có model<br/>(canary như sync)"]
  api -->|"PutItem source = read_miss"| table
  api -->|"đọc điểm"| s3[("S3")]

  client -->|"POST /v1/users/{id}/predictions"| apigw
  apigw -->|"$default"| api

  dev(["make aws-precompute"]) --> disp["geolife-precompute-dispatch"]
  disp -->|"mỗi user một message"| q[["SQS geolife-precompute"]]
  q -->|"tối đa 5 cùng lúc"| worker["geolife-worker:live"]
  worker -->|"PutItem source = precompute"| table
```

| Thành phần | Vai trò |
| --- | --- |
| Bảng `geolife-predictions` | Mỗi user một item: kết quả trên toàn bộ điểm, model và bản dữ liệu đã tính, hạn dùng |
| Reader `geolife-reader` | Phục vụ `GET`: đọc bảng; trượt thì gọi function API rồi trả kết quả của nó. Không ghi bảng |
| Function API `geolife-api` | Tính khi reader gọi (event `compute`) và khi client gọi `POST` sync; ghi kết quả khi request không có `start` / `end` |
| Dispatcher + hàng đợi tính sẵn + worker | Lần chạy tính sẵn cho nhóm user, dùng chung worker của job |

## 2. Luồng đọc

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as API Gateway
  participant R as geolife-reader:live
  participant T as DynamoDB geolife-predictions
  participant A as geolife-api:live

  C->>G: GET /v1/users/83/prediction
  G->>R: route GET /v1/users/{userId}/prediction
  R->>T: GetItem user_id = 83
  alt item dùng được
    R-->>C: 200, kết quả + stored {hit: true, source, computed_at, expires_at, model_version, data_version}
  else không có item, item không dùng được, hoặc bảng lỗi
    R->>A: Invoke {"kind": "compute", "user_id": 83}
    A->>A: đọc điểm, chạy model
    A->>T: PutItem source = read_miss
    A-->>R: {statusCode: 200, result, stored}
    R-->>C: 200, kết quả + stored {hit: false, ...}
  end
```

- **Client chỉ gọi một lần.** Kết quả có ngay ở lần gọi trượt, không phải gọi thêm `POST` rồi đọc lại.
- **Lỗi của request giữ nguyên như sync.** Function API trả `404 user_not_found`, `404 no_points`, `503 data_unavailable`… thì reader trả đúng mã đó.
- **Lần đọc sau trúng bảng**, vì function API đã ghi item `source = read_miss`.

## 3. Bốn endpoint: ai đọc bảng, ai ghi bảng

| Request | Đọc bảng | Chạy model | Ghi bảng |
| --- | --- | --- | --- |
| `GET /v1/users/{id}/prediction` | Có | Chỉ khi trượt (ở function API) | Chỉ khi trượt (`read_miss`, do function API ghi) |
| `POST /v1/users/{id}/predictions`, không có `start` / `end` | Không | Có | Có (`sync`) |
| `POST /v1/users/{id}/predictions`, có `start` hoặc `end` | Không | Có | Không |
| `POST /v1/users/{id}/prediction-jobs`, `GET /v1/jobs/{id}` | Không | Có (worker) | Không |

- **Item là câu trả lời của `POST` không có `start` / `end`.** Kết quả trên một khoảng thời gian là câu hỏi khác, nên không ghi đè item và không đọc từ item.
- **`POST` không đọc bảng.** Client gọi `POST` để tính lại hoặc để hỏi một khoảng thời gian; đọc bảng ở đây chỉ thêm một lần gọi DynamoDB vào request sync.
- **Job không ghi bảng.** Kết quả của job đã có chỗ riêng (bảng `geolife-jobs`) và job có thể mang `start` / `end`.

## 4. Lần chạy tính sẵn

```mermaid
sequenceDiagram
  autonumber
  participant M as make aws-precompute
  participant P as geolife-precompute-dispatch
  participant S as S3
  participant Q as SQS geolife-precompute
  participant W as geolife-worker:live
  participant T as DynamoDB geolife-predictions

  M->>P: Invoke {"users": n}
  P->>S: GetObject data/serving/v_2/manifest.json
  P->>P: lấy mẫu n user (seed cố định), run_id = giờ hiện tại
  P->>Q: SendMessageBatch, mỗi user một message {"kind": "precompute", run_id, user_id}
  Q->>W: event source mapping, batch 1, tối đa 5 cùng lúc
  W->>S: đọc điểm của user
  W->>W: model.predict
  W->>T: PutItem source = precompute, run_id
```

- **Dispatcher chỉ đọc manifest**, không đọc điểm GPS; điểm của từng user do worker đọc.
- **Nhóm user không lưu thành file.** Cùng manifest và cùng seed luôn cho cùng nhóm; đổi bản dữ liệu thì nhóm được chọn lại.
- **Mỗi user một message, `batch_size = 1`.** Một user lỗi không làm user khác chạy lại.
- **Worker dùng lại `geolife-worker`.** Handler phân biệt message tính sẵn với message job bằng `kind`; hai loại dùng chung image, model đã nạp và canary.

## 5. Chọn thành phần

| Việc | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Nơi lưu | DynamoDB on-demand, khoá `user_id` | ElastiCache (Redis), object trên S3 | Đọc theo khoá vài ms, không tính tiền khi rảnh, quyền bằng IAM, Lambda gọi được mà không vào VPC; TTL tự xoá item cũ. ElastiCache tính tiền theo giờ và buộc Lambda vào VPC |
| Phục vụ `GET` | Function riêng, 256 MB, không nạp model | Endpoint trong function API | Lần đọc trúng không chờ pha init nạp model (1,2 s so với 8,7 s) và không chiếm 30 slot của function API |
| Khi trượt | Reader gọi thẳng alias `live` của function API (`lambda:InvokeFunction`) | Trả `404` để client tự gọi `POST`; reader tự nạp model | Client gọi một lần và luôn có kết quả. Gọi qua alias `live` nên lần tính đi qua canary như sync; reader vẫn nhẹ khi trúng |
| Hàng đợi tính sẵn | SQS riêng + DLQ riêng | Chung hàng đợi job | `maximum_concurrency` riêng: lần chạy không chiếm hết worker của job; DLQ riêng cho alarm riêng |
| Ghi item | `PutItem` không điều kiện, lần ghi sau thay lần trước | Ghi có điều kiện theo `computed_at` | Cùng model và bản dữ liệu cho cùng kết quả; reader kiểm item trước khi trả (mục 6) nên item của model đã gỡ chỉ dẫn tới một lần tính lại |
| Đọc DynamoDB | Eventually consistent | Strongly consistent | Nửa chi phí; item được ghi trước lần đọc từ nhiều giây trở lên |
| Gọi lần chạy | Gọi tay | EventBridge Scheduler | Dữ liệu điểm là bản tĩnh: chỉ cần chạy lại khi đổi model hoặc bản dữ liệu. Chạy theo lịch là thêm một schedule gọi dispatcher |

## 6. Item và điều kiện dùng được

| Thuộc tính | Kiểu | Ghi chú |
| --- | --- | --- |
| `user_id` | N | Khoá chính |
| `result` | S | Chuỗi JSON, đúng body của response sync; chuỗi giữ nguyên số thực (Number của DynamoDB đọc ra `Decimal`) |
| `model_version` | N | Registry version đã chạy |
| `data_version` | S | Bản dữ liệu điểm, vd. `v_2` |
| `source` | S | `precompute` \| `read_miss` \| `sync` |
| `computed_at` | S | `2026-12-05T11:23:10.210Z` |
| `expires_at` | N | Epoch giây, `computed_at` + 7 ngày; cột TTL |
| `run_id` | S | Lần chạy tính sẵn; chỉ có khi `source = precompute` |

Item dưới 1 KB: một lần ghi 1 WRU, một lần đọc 0,5 RRU.

Reader dùng item khi cả ba điều kiện đúng (`unusable_reason`); sai một điều kiện thì tính lại:

| Điều kiện | Vì sao |
| --- | --- |
| `model_version` thuộc các model đang phục vụ (`SERVING_MODEL_VERSIONS`) | Sau khi đổi model, item của model cũ vẫn nằm trong bảng tới khi hết hạn |
| `data_version` trùng bản dữ liệu đang phục vụ (`DATA_VERSION`) | Kết quả cũ không còn ứng với điểm của user |
| `expires_at` chưa tới | DynamoDB xoá item hết hạn trong nền, có thể trễ nhiều giờ, nên reader tự so với giờ hiện tại |

**TTL 7 ngày.** User ngoài nhóm tính sẵn chờ model chạy ở lần đọc đầu, rồi đọc kết quả đó trong 7 ngày. Muốn mọi user trong nhóm luôn trúng bảng thì chu kỳ chạy tính sẵn phải ngắn hơn TTL.

## 7. Canary

Mọi lần tính đều đi qua alias `live`, nên chia theo `canary_weight` như sync và job ([`deploy_strategies.md`](../release/deploy_strategies.md)). Item ghi `model_version` của version đã tính.

`SERVING_MODEL_VERSIONS` là model của `live`, thêm model của `@challenger` khi alias đang chia traffic. Terraform tính danh sách này từ `models.auto.tfvars.json`, nên reader đổi theo trong cùng lần `make aws-promote`.

| Lúc | Model được phục vụ | Item dùng được |
| --- | --- | --- |
| Canary (v1 `live`, v3 challenger) | 1, 3 | Item của v1 và v3 |
| Chốt v3 | 3 | Item của v3; user có item v1 được tính lại ở lần đọc kế tiếp |
| Huỷ canary | 1 | Item của v1 |

Sau khi đổi model, chạy `make aws-precompute` để nhóm tính sẵn trúng bảng ngay từ lần đọc đầu.

## 8. Lỗi

**Đọc:**

| Trường hợp | Response |
| --- | --- |
| Có item dùng được | `200`, `stored.hit = true` |
| Không có item, item không dùng được, không đọc được bảng | Function API tính: `200` với `stored.hit = false`, hoặc lỗi của request như sync |
| Function API tính xong nhưng không ghi được bảng | `200` với `stored = {"hit": false}`; lần đọc sau tính lại |
| Không gọi được function API: bị throttle, lỗi function, quá `COMPUTE_TIMEOUT_S` | `503 compute_unavailable` |
| `userId` không phải số nguyên ≥ 0 | `400 invalid_request` (reader trả, không gọi function API) |

**Thời gian chờ khi trượt.** Các giới hạn xếp lồng nhau, để reader luôn trả được `503` theo contract trước khi API Gateway cắt request:

```
client DynamoDB của reader: 1 s × tối đa 2 lần
  < COMPUTE_TIMEOUT_S = api_timeout − 2 = 27 s   (reader chờ function API)
  < timeout của reader = api_timeout = 29 s
  < timeout của integration = 30 s               (tối đa của HTTP API)
```

Lời gọi function API không thử lại (`total_max_attempts = 1`): lần gọi hết giờ có thể vẫn đang chạy model, gọi lại sẽ tính hai lần.

**Tính sẵn** ([`worker.py`](../../../../src/geolife_api/precompute/worker.py)):

| Trường hợp | Item | Message |
| --- | --- | --- |
| Thành công | Ghi / thay item | Xoá |
| Lỗi của input (`no_points`, `user_not_found`) | Không ghi | Xoá, không thử lại |
| Lỗi tạm thời, lần nhận n < 3 | Giữ item cũ | Hiện lại sau `n × 30` giây |
| Lỗi tạm thời lần thứ 3, worker bị dừng 3 lần, body sai định dạng | Giữ item cũ | Vào DLQ, alarm `geolife-precompute-dlq` |

Message tính sẵn không có trạng thái để đánh dấu: user lỗi chỉ đơn giản là không có item mới, và lần đọc của user đó tính lại. Vì vậy `maxReceiveCount` bằng đúng số lần chạy (3), không có lần nhận dư như hàng đợi job.

## 9. Cấu hình

| Giá trị | Mặc định | Biến | Vì sao |
| --- | --- | --- | --- |
| Nhóm tính sẵn | 100 user, seed 42 | `precompute_users`, `precompute_seed` | Cùng nhóm ở mọi lần chạy trên cùng bản dữ liệu |
| TTL của item | 7 ngày | `predictions_ttl_days` | Mục 6 |
| Concurrency của hàng đợi tính sẵn | 5 | `precompute_max_concurrency` | Dưới 10 của hàng đợi job: lúc lần chạy đang chạy, job của client vẫn có worker |
| RAM / timeout của reader | 256 MB / `api_timeout` (29 s) | `reader_memory`, `api_timeout` | Lần trúng chạy 16 ms, dùng 116 MB; timeout phải đủ chờ function API khi trượt |
| Reserved concurrency của reader | 20 | `reader_reserved_concurrency` | Trần chi phí; trần thật của lần đọc là throttling của stage (30 request/giây) |
| `COMPUTE_TIMEOUT_S` | 27 s | `api_timeout − 2` | Mục 8 |
| Client DynamoDB | kết nối 1 s, đọc 1 s, tối đa 2 lần | `CLIENT_CONFIG` ([`store.py`](../../../../src/geolife_api/precompute/store.py)) | Bảng chậm thì chuyển sang tính, không giữ request |
| Dispatcher | 256 MB / 60 s | `precompute.tf` | Chỉ đọc manifest và gửi message theo lô 10 |

Lần trượt dùng một slot của function API (reserved concurrency 30), như một request sync.

## 10. Giám sát

| Nguồn | Nội dung |
| --- | --- |
| Log `event = "stored_lookup"` (reader) | `outcome`: `hit`, `computed`, `error` (kèm `code`), `compute_unavailable`; `miss`: `not_stored`, `stale` (kèm `reason`), `table_unavailable`; `computeMs`, `computeColdStart` |
| Log `event = "precompute"` (worker) | `runId`, `userId`, `receiveCount`, `modelVersion`, `status`, `processMs` |
| Log `event = "prediction"` | Dòng log dự đoán của mọi lần tính, `source` = `sync` \| `read_miss` \| `job` \| `precompute` ([`monitoring.md`](../monitoring/monitoring.md)) |
| Alarm | `geolife-precompute-dlq`, `geolife-reader-errors`, `geolife-reader-throttles`, `geolife-dispatch-errors` |
| Dashboard `geolife`, hàng 5 | Số lần đọc theo `outcome`; `Duration` và `Invocations` của reader (gồm thời gian chờ function API khi trượt); hàng đợi tính sẵn và DLQ |

Tỉ lệ trúng bảng lấy từ log bằng Logs Insights, không phát thành metric riêng.

Job drift bỏ dòng `source = "precompute"`: lần chạy tính sẵn chạy model cho cả nhóm trong vài chục giây và sẽ chiếm gần hết cửa sổ 5 phút của job drift.

## 11. Số chốt trên AWS

Chi tiết phép đo: [`measure_aws/precompute.ipynb`](../../../../measure_aws/precompute.ipynb).

![Thời gian phía client: đọc trúng, đọc trượt, gọi sync](../images/precompute_read_latency.png)

| Đo | Số | Dùng cho quyết định |
| --- | --- | --- |
| Reader khi trúng bảng | 16 ms (ấm), init 1,2 s, 116 / 256 MB; client ~205 ms | Function đọc riêng, 256 MB |
| Đọc trượt so với `POST` sync cùng user | 518 ms so với 452 ms ở trung vị (function API ấm): reader và lời gọi Lambda thêm ~50 ms | Tính trong lần đọc thay cho để client tự fallback |
| Lần chạy tính sẵn 100 user | 14–49 s, do cold start của worker quyết định | Tăng `precompute_max_concurrency` nếu cần nhanh hơn, không tăng RAM |
| Trần số lần đọc | 10 luồng ở ~40 request/giây: 15% nhận `429` từ stage | Nâng `throttle_rate` trước khi nâng `reader_reserved_concurrency` |
| Chi phí mỗi 1 triệu lần đọc | Trúng ≈ 1,6 USD; trượt ≈ 11,1 USD; sync ≈ 9,7 USD | Tính sẵn cho nhóm user hay mở app |
| Chi phí khác | 1 lần chạy 100 user ≈ 0,004 USD; cố định ≈ 0,7 USD/tháng (long polling + 4 alarm) | |
