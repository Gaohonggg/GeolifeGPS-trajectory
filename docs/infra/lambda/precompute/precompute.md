# Kết quả lưu sẵn: tính trước phía server, đọc khi mở app, fallback sync

Endpoint sync chạy model trong request: user nhẹ mất vài trăm ms, user nặng nhất 4–7 giây, và request đầu tiên vào một execution environment mới phải chờ nạp model. Job async ([`async_jobs.md`](../async/async_jobs.md)) tránh giữ kết nối nhưng client vẫn phải chờ model chạy xong. Kết quả lưu sẵn đẩy việc chạy model ra trước: server chạy model cho một nhóm user (lần chạy tính sẵn), lưu kết quả theo user; khi mở app, client đọc kết quả đó bằng một lần đọc theo khoá, không chạy model. User không có kết quả dùng được thì client gọi sync như trước.

Trang này mô tả luồng, item trong bảng, điều kiện một kết quả được trả, canary, lỗi, cấu hình, cách kiểm và số đo trên AWS. Contract của endpoint đọc nằm trong [`docs/openapi.yaml`](../../../openapi.yaml) (`getStoredPrediction`).

Phạm vi hiện tại: dữ liệu điểm là bản tĩnh `v_2` trên S3; nhóm tính sẵn là 100 user lấy ngẫu nhiên (seed cố định) từ manifest của bản dữ liệu, các user còn lại đi đường sync; lần chạy tính sẵn được gọi bằng tay (`make aws-precompute`).

## 1. Luồng

### Lần chạy tính sẵn

```mermaid
sequenceDiagram
  autonumber
  participant M as make aws-precompute
  participant P as Lambda geolife-precompute-dispatch
  participant S as S3 (manifest, điểm, model)
  participant Q as SQS geolife-precompute
  participant W as Lambda geolife-worker (alias live)
  participant T as DynamoDB geolife-predictions

  M->>P: Invoke {"users": n} (không truyền thì PRECOMPUTE_USERS)
  P->>S: GetObject data/serving/v_2/manifest.json
  P->>P: lấy mẫu n user (seed cố định), run_id = giờ hiện tại
  P->>Q: SendMessageBatch, mỗi user một message {"kind": "precompute", "run_id", "user_id"}
  P-->>M: {"run_id", "dispatched"}
  Q->>W: event source mapping, batch 1, tối đa 5 lần gọi cùng lúc
  W->>S: đọc điểm của user
  W->>W: model.predict (cùng hàm với endpoint sync)
  W->>T: PutItem: kết quả, model_version, data_version, source = precompute, run_id, expires_at
  W-->>Q: batchItemFailures rỗng → Lambda xoá message
  M->>T: Scan tới khi đủ n item của run_id (hoặc hàng đợi rỗng, không tiến triển 30 giây)
```

- **Dispatcher chỉ đọc manifest.** Manifest có danh sách user của bản dữ liệu (không có điểm GPS), nên dispatcher chạy với 256 MB trong 1,6 giây kể cả pha init (mục 9). Điểm của từng user do worker đọc lúc chạy model, đúng như job của client.
- **Nhóm user không lưu thành file.** Cùng manifest và cùng seed luôn cho cùng nhóm (danh sách user được sort trước khi lấy mẫu), nên mọi lần chạy trên cùng bản dữ liệu tính lại đúng nhóm đó. Đổi bản dữ liệu thì nhóm được chọn lại từ danh sách user của bản mới.
- **Mỗi user một message, `batch_size = 1`.** Một user lỗi không làm user khác phải chạy lại; số lần chạy cùng lúc do `maximum_concurrency` của event source mapping quyết định, không phụ thuộc cách chia message.
- **Worker dùng lại function `geolife-worker`.** Handler `worker` nhận message của cả hai hàng đợi và phân biệt bằng `kind` trong body (`is_precompute`): message tính sẵn đi vào `PrecomputeWorker`, message job đi vào worker của job. Hai loại dùng chung image, model đã nạp và RAM.
- **`run_id`** là giờ dispatcher chạy (định dạng `2026-12-04T12:01:26.480Z`), ghi vào item để biết item thuộc lần chạy nào.

### Đọc khi mở app, fallback sync

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as API Gateway
  participant R as Lambda geolife-reader (alias live)
  participant T as DynamoDB geolife-predictions
  participant A as Lambda geolife-api (alias live)

  C->>G: GET /v1/users/83/prediction
  G->>R: route GET /v1/users/{userId}/prediction
  R->>T: GetItem user_id = 83 (eventually consistent)
  alt có item, model và bản dữ liệu đang phục vụ, chưa hết hạn
    R-->>C: 200, kết quả + precomputed {source, computed_at, expires_at, model_version, data_version, run_id}
  else không có item / item không dùng được / bảng lỗi
    R-->>C: 404 not_precomputed | 404 precomputed_stale | 503 precomputed_unavailable
    C->>G: POST /v1/users/83/predictions (không start / end)
    G->>A: route $default
    A->>A: đọc điểm, chạy model
    A->>T: PutItem source = sync
    A-->>C: 200, kết quả
  end
```

- **Route riêng.** API Gateway ưu tiên route cụ thể hơn `$default`: chỉ `GET /v1/users/{userId}/prediction` tới reader, mọi path khác vẫn tới function API.
- **Ba cách gọi, ba hành vi:**

| Request | Đọc bảng | Chạy model | Ghi bảng |
| --- | --- | --- | --- |
| `GET /v1/users/{id}/prediction` (chỉ có `userId`) | Có | Không | Không |
| `POST /v1/users/{id}/predictions` không có `start` / `end` | Không | Có | Có (`source = sync`) |
| `POST /v1/users/{id}/predictions` có `start` hoặc `end` | Không | Có | Không |

Item là kết quả trên toàn bộ điểm của user, tức đúng câu trả lời của `POST` không có `start` / `end`. Kết quả trên một khoảng thời gian là một câu hỏi khác, nên không ghi đè item và không đọc từ item. `POST` không đọc bảng: client gọi `POST` khi đã biết không có kết quả dùng được, hoặc khi muốn chạy lại; đọc bảng ở đây chỉ thêm một lần gọi DynamoDB vào request sync.

- **Lần đọc sau có kết quả.** Sau fallback, item `source = sync` có trong bảng, nên lần `GET` sau của user đó trả 200 mà không cần lần chạy tính sẵn kế tiếp.
- **Ghi của sync không làm hỏng response.** Không ghi được bảng thì endpoint sync log cảnh báo và vẫn trả 200 với kết quả vừa tính.

## 2. Chọn thành phần

| Việc | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Nơi lưu kết quả | DynamoDB on-demand, khoá `user_id` | ElastiCache (Redis), object JSON trên S3 | Đọc theo khoá trong vài ms, không tính tiền khi không có request, quyền bằng IAM, Lambda gọi được mà không vào VPC; TTL tự xoá item cũ. ElastiCache tính tiền theo giờ kể cả khi rảnh và buộc Lambda vào VPC (kéo theo VPC endpoint hoặc NAT để đọc S3). GetObject của S3 chậm hơn GetItem một bậc và tính tiền theo request cao hơn |
| Đọc kết quả | Function riêng `geolife-reader` (256 MB, không nạp model) sau route riêng | Thêm endpoint vào function API | Function API nạp model trong pha init (nhiều giây, 2 048 MB): một lần đọc rơi vào environment mới phải chờ model mà nó không dùng. Reader có reserved concurrency riêng, nên lượt mở app không chiếm 30 slot của function API dành cho sync |
| Hàng đợi | SQS riêng `geolife-precompute` + DLQ riêng | Dùng chung hàng đợi job | `maximum_concurrency` riêng: một lần chạy cho nhiều user không chiếm hết worker của job từ client. Message tính sẵn không có trạng thái trong bảng job, nên cách thử lại và DLQ khác (mục 5); DLQ riêng cho alarm riêng |
| Worker | Function `geolife-worker` sẵn có | Function riêng cho tính sẵn | Cùng image, cùng model, cùng alias `live` và cùng canary với job; không phải đóng version và promote thêm một function chạy model |
| Ghi item | `PutItem` không điều kiện, lần ghi sau thay lần trước | Ghi có điều kiện theo `computed_at` | Cùng model và cùng bản dữ liệu cho cùng kết quả, nên thứ tự ghi chỉ quyết định `model_version` của item khi hai model cùng được phục vụ (canary). Reader kiểm item trước khi trả (mục 3), nên item của model không còn phục vụ chỉ làm client gọi sync, không trả kết quả sai |
| Đọc DynamoDB | Eventually consistent | Strongly consistent | Một nửa chi phí; item được ghi trước lúc client đọc nhiều giây trở lên |
| Gọi lần chạy | Gọi tay (`make aws-precompute`) | EventBridge Scheduler | Dữ liệu điểm là bản tĩnh: chạy lại chỉ cần khi đổi model hoặc bản dữ liệu. Chạy theo lịch là thêm một schedule gọi dispatcher (như job drift), không đổi code |

## 3. Item và điều kiện dùng được

**Item trong bảng `geolife-predictions`** ([`src/geolife_api/precompute/store.py`](../../../../src/geolife_api/precompute/store.py)):

| Thuộc tính | Kiểu | Ghi chú |
| --- | --- | --- |
| `user_id` | N | Khoá chính; mỗi user một item |
| `result` | S | Chuỗi JSON, đúng body của response sync (`UserPrediction`); chuỗi giữ nguyên số thực, kiểu Number của DynamoDB đọc ra `Decimal` |
| `model_version` | N | Registry version của model đã chạy |
| `data_version` | S | Bản dữ liệu điểm, vd. `v_2` (tên thư mục cuối của `POINTS_URI`) |
| `source` | S | `precompute` \| `sync` |
| `computed_at` | S | `2026-12-04T12:01:43.830Z` |
| `expires_at` | N | Epoch giây, `computed_at` + 7 ngày; cột TTL |
| `run_id` | S | Lần chạy tính sẵn; chỉ có khi `source = precompute` |

Item khoảng 0,5–1 KB, nên một lần ghi là 1 WRU và một lần đọc eventually consistent là 0,5 RRU.

**Reader trả item khi cả ba điều kiện đúng** (`unusable_reason`), kiểm theo thứ tự:

| Điều kiện | Sai thì | Vì sao cần |
| --- | --- | --- |
| `model_version` thuộc các model đang phục vụ (`SERVING_MODEL_VERSIONS`) | 404 `precomputed_stale` | Sau `make aws-promote` đổi model, item của model cũ vẫn còn trong bảng tới khi hết hạn |
| `data_version` trùng bản dữ liệu đang phục vụ (`DATA_VERSION`) | 404 `precomputed_stale` | Đổi bản dữ liệu thì kết quả cũ không còn ứng với điểm của user |
| `expires_at` chưa tới | 404 `precomputed_stale` | DynamoDB xoá item hết hạn trong nền, có thể trễ nhiều giờ tới vài ngày, nên reader tự so với giờ hiện tại |

Message của lỗi nói rõ lý do (vd. `stored result was made by model version 3; serving model versions: 1`). Không có item thì 404 `not_precomputed`. Với client, mọi response khác 200 đều có cùng cách xử lý: gọi `POST /v1/users/{id}/predictions`.

**TTL 7 ngày.** Kết quả chỉ được trả khi còn trong hạn; hết hạn thì client gọi sync và item được ghi lại với hạn mới. Lần chạy tính sẵn thưa hơn TTL (vd. mỗi tháng) thì phần lớn thời gian user đi đường sync một lần rồi đọc kết quả của chính lần sync đó trong 7 ngày; muốn mọi user trong nhóm luôn có kết quả thì chu kỳ chạy phải ngắn hơn TTL.

## 4. Canary

Kết quả lưu sẵn đi theo cùng cơ chế canary với sync và job ([`deploy_strategies.md`](../release/deploy_strategies.md) mục 3):

- **Lần chạy tính sẵn:** event source mapping gọi alias `live` của worker, alias chia `canary_weight` % số lần gọi sang version của `@challenger`. Mỗi user trong nhóm chạy bằng model của version nhận message; item ghi `model_version` của model đó.
- **Ghi từ sync:** function API cũng gọi qua alias `live`, nên item `source = sync` mang model của version đã trả response.
- **Reader:** `SERVING_MODEL_VERSIONS` là model của alias `live`, thêm model của `@challenger` khi alias đang chia traffic (function API hoặc worker có canary). Terraform tính danh sách này từ `models.auto.tfvars.json` (`local.serving_model_versions` trong [`precompute.tf`](../../../../infra/app/precompute.tf)); danh sách đổi thì Lambda đóng version mới của reader và alias `live` của reader chuyển sang, trong cùng lần `make aws-promote`.

| Lúc | Model được phục vụ | Item còn trả được |
| --- | --- | --- |
| Canary đang chạy (v1 live, v3 challenger) | 1, 3 | Item của v1 và v3 |
| Chốt: v3 lên `@champion`, `make aws-promote` | 3 | Chỉ item của v3; item của v1 trả 404 `precomputed_stale` tới khi user gọi sync hoặc lần chạy tính sẵn kế tiếp |
| Huỷ: xoá `@challenger`, `make aws-promote` | 1 | Chỉ item của v1 |

Sau khi đổi model, chạy `make aws-precompute` để nhóm tính sẵn có lại kết quả bằng model mới.

## 5. Lỗi và thử lại

**Đọc** (reader):

| Trường hợp | Response | Client |
| --- | --- | --- |
| Có item dùng được | 200 + `precomputed` | Dùng kết quả |
| Không có item | 404 `not_precomputed` | Gọi sync |
| Item của model / bản dữ liệu không còn phục vụ, hoặc đã hết hạn | 404 `precomputed_stale` | Gọi sync |
| Không đọc được bảng (timeout 1 giây, tối đa 2 lần) | 503 `precomputed_unavailable` | Gọi sync |
| `userId` không phải số nguyên ≥ 0 | 400 `invalid_request` | |
| Reader bị throttle (vượt reserved concurrency) hoặc lỗi function | 429 / 5xx từ API Gateway | Gọi sync |

Reader không kiểm user có tồn tại trong bản dữ liệu hay không: user không có trong bảng đều trả `not_precomputed`, và lần gọi sync sau đó trả `404 user_not_found` theo contract của sync.

**Tính sẵn** (worker, [`src/geolife_api/precompute/worker.py`](../../../../src/geolife_api/precompute/worker.py)):

| Trường hợp | Item | Message | Log `event = "precompute"` |
| --- | --- | --- | --- |
| Thành công | Ghi / thay item của user | Xoá | `status = succeeded`, `processMs` |
| Lỗi của input (4xx: `no_points`, `user_not_found`) | Không ghi | Xoá, không thử lại | `skipped` + `errorCode` |
| Lỗi tạm thời lần nhận thứ n < 3 (đọc S3, chưa nạp được model, không ghi được bảng, exception lạ) | Giữ item cũ | Hiện lại sau `n × 30` giây | `retrying` |
| Lỗi tạm thời lần nhận thứ 3 | Giữ item cũ | Hiện lại ngay; lần nhận kế tiếp vượt `maxReceiveCount = 3` nên SQS chuyển vào DLQ | `failed` |
| Worker bị dừng giữa chừng (timeout, hết RAM) | Giữ item cũ | Hiện lại sau visibility timeout (540 giây); hết 3 lần nhận thì vào DLQ | |
| Body sai định dạng | | Hiện lại ngay mỗi lần, vào DLQ sau 3 lần nhận | log lỗi `is not a valid precompute message` |
| Message trùng (SQS giao ít nhất một lần) | Ghi lại cùng kết quả | Xoá | `succeeded` |

Khác với job, message tính sẵn không có trạng thái để đánh dấu: user lỗi đơn giản là không có item mới, và lần đọc của user đó trả item cũ (nếu còn dùng được) hoặc fallback sync. Vì vậy `maxReceiveCount` bằng đúng số lần chạy, không có lần nhận dư như hàng đợi job. Message vào DLQ bật alarm `geolife-precompute-dlq`.

## 6. Cấu hình

| Giá trị | Mặc định | Ở đâu | Vì sao |
| --- | --- | --- | --- |
| Số user của nhóm tính sẵn | 100 | `precompute_users` (`PRECOMPUTE_USERS` của dispatcher); `make aws-precompute ARGS="--users N"` cho một lần chạy | Phạm vi hiện tại: một phần user có kết quả sẵn, phần còn lại đi sync |
| Seed lấy mẫu | 42 | `precompute_seed` | Cùng nhóm ở mọi lần chạy trên cùng bản dữ liệu |
| TTL của item | 7 ngày | `predictions_ttl_days` (`PREDICTIONS_TTL_DAYS` của API và worker) | Mục 3 |
| `maximum_concurrency` của hàng đợi tính sẵn | 5 | `precompute_max_concurrency` | Nhỏ hơn `worker_max_concurrency` (10) của hàng đợi job: hai event source mapping có trần riêng, nên lúc lần chạy đang chạy job của client vẫn có worker |
| `batch_size` | 1 | Event source mapping | Mục 1 |
| Số lần chạy / `maxReceiveCount` | 3 / 3 | `job_max_receives` | Mục 5 |
| Chờ giữa các lần thử | 30, 60 giây | `job_retry_delay_s` | Như job |
| Visibility timeout | 540 giây | `6 × worker_timeout` | Như hàng đợi job |
| Giữ message | 4 ngày (hàng đợi), 14 ngày (DLQ) | `precompute.tf` | Message gửi lúc `make aws-pause` còn nằm lại để chạy khi bật lại |
| RAM / timeout của reader | 256 MB / 5 giây | `reader_memory`; `precompute.tf` | Reader chỉ chạy FastAPI và một GetItem: 16 ms, dùng 114 MB, init 1,2 giây (mục 9) |
| Reserved concurrency của reader | 20 | `reader_reserved_concurrency` | Trần chi phí và tách khỏi slot của function API; một lần đọc ấm chạy 16 ms nên 20 slot phục vụ vài trăm lần đọc mỗi giây, trên mức throttling của stage (30 request/giây, burst 60): trần thật là throttling (mục 9) |
| Timeout của client DynamoDB | kết nối 1 giây, đọc 1 giây, tối đa 2 lần | `CLIENT_CONFIG` trong `store.py` | Bảng chậm thì reader trả 503 sớm để client gọi sync; endpoint sync không giữ response lại vì lần ghi |
| RAM / timeout của dispatcher | 256 MB / 60 giây | `precompute.tf` | Chỉ đọc manifest và gửi message theo lô 10 |

## 7. Giám sát

| Nguồn | Nội dung |
| --- | --- |
| Log `event = "precompute_dispatch"` (dispatcher) | `runId`, `dispatched` |
| Log `event = "precompute"` (worker) | `runId`, `userId`, `receiveCount`, `modelVersion`, `status`, `processMs`, `errorCode` |
| Log `event = "prediction"`, `source = "precompute"` (worker) | Dòng log dự đoán như sync và job ([`monitoring.md`](../monitoring/monitoring.md) mục 2) |
| Log `event = "precomputed_lookup"` (reader) | `userId`, `outcome` (`hit`, `not_precomputed`, `precomputed_stale`, `precomputed_unavailable`), `modelVersion`, `source` khi có item |
| Alarm | `geolife-precompute-dlq`; `geolife-reader-errors`, `geolife-reader-throttles`, `geolife-dispatch-errors` |
| Dashboard `geolife`, hàng 5 | Số lần đọc theo `outcome` (Logs Insights); `Duration` p50 / p95 và `Invocations` của reader; hàng đợi tính sẵn và DLQ |

Tỉ lệ đọc được (`hit` trên tổng số lần đọc) lấy từ log bằng Logs Insights, không phát thành metric riêng: số lần đọc và `outcome` đủ để biết bao nhiêu lượt mở app phải fallback sync.

**Drift bỏ qua dự đoán tính sẵn.** Job drift lọc `$.source != "precompute"`: lần chạy tính sẵn chạy model cho cả nhóm user trong vài chục giây, nên trong cửa sổ 5 phút của job drift nó chiếm gần hết số dòng log và làm phân bố input / output là phân bố của nhóm tính sẵn, không phải của traffic thật. Dự đoán từ sync (kể cả các lần fallback) vẫn được tính.

## 8. Chạy và kiểm

**Test** (moto giả DynamoDB và SQS, không gọi AWS): `uv run pytest tests/api/test_precompute.py`.

| Test | Kiểm |
| --- | --- |
| `test_table_round_trip`, `test_later_write_replaces_item`, `test_table_errors_are_reported` | Item đọc lại giống item đã ghi; lần ghi sau thay lần trước; lỗi của DynamoDB thành `PredictionsUnavailable` |
| `test_unusable_reason` | Item của model / bản dữ liệu không phục vụ, item hết hạn bị từ chối; item của challenger trong lúc canary được trả |
| `test_choose_users_is_fixed_by_seed_and_sorted`, `test_dispatch_sends_one_message_per_user`, `test_dispatch_handler` | Cùng seed cùng nhóm; mỗi user một message; handler dựng từ biến môi trường như trên Lambda |
| `test_worker_stores_result_of_its_model`, `test_duplicate_message_writes_same_result` | Item mang model của worker, `run_id`, `source = precompute`; message trùng ghi cùng kết quả |
| `test_input_error_is_skipped_without_retry` | `no_points`: không có item, message xoá |
| `test_transient_error_is_retried_then_succeeds`, `test_transient_error_goes_to_dlq_after_max_receives`, `test_failed_write_is_retried`, `test_model_unavailable_is_retried` | Lỗi tạm thời thử lại sau `n × 30` giây; hết 3 lần thì vào DLQ |
| `test_malformed_message_goes_to_dlq` | Body sai định dạng vào DLQ |
| `test_lambda_worker_routes_precompute_and_job_messages` | Handler `worker` chạy message tính sẵn và message job trong cùng một batch |
| `test_reader_returns_stored_result`, `test_reader_404`, `test_reader_503_when_table_unavailable`, `test_reader_rejects_bad_user_id`, `test_reader_lambda_handler` | 200 kèm `precomputed`; 404 `not_precomputed` / `precomputed_stale`; 503; 400; handler qua Mangum |
| `test_sync_stores_result_without_time_range`, `test_sync_with_time_range_does_not_store`, `test_sync_answers_when_store_fails`, `test_sync_without_table_does_not_store` | Ghi từ sync theo bảng ở mục 1 |

**Trên AWS:**

```bash
make aws-precompute                                # gọi dispatcher, chờ đủ item, in số item theo model version
make aws-precompute-status                         # item theo nguồn ghi, model version, bản dữ liệu, lần chạy; hàng đợi và DLQ
make aws-smoke                                     # có thêm GET kết quả lưu sẵn (200 với user 83, 404 với user lạ)
API_URL=$(make -s aws-url) uv run pytest -m integration   # contract của getStoredPrediction; GET khớp response sync vừa gọi
```

Endpoint đọc chỉ có trên AWS: ở local, `make serve` chạy function API, không có route tới reader.

## 9. Kết quả trên AWS

Đo ngày 2026-12-04 bằng notebook [`measure_aws/precompute.ipynb`](../../../../measure_aws/precompute.ipynb), image `3e674d9b385b`, dữ liệu `v_2` (546 user). Alias `live` của function API ở version 22 (registry v1), của worker ở version 3 (v1); cả hai chia 20% sang version của registry v3. Worker 2 048 MB, reader 256 MB. Thời gian phía client đo từ máy dev ở Việt Nam tới `ap-southeast-1`.

### P1. Một lần chạy tính sẵn

**Xét:** gọi dispatcher cho nhóm 100 user, quét bảng mỗi 2 giây tới khi đủ item của `run_id`; đọc dòng log `precompute`, `prediction` và `platform.report` của worker. So thêm hai lần chạy khác trên cùng image, đọc từ log.

![Tiến độ lần chạy và thời gian xử lý một user](../images/precompute_run.png)

| | Ngay sau deploy (12:01) | Worker ấm (12:09) | Sau 40 phút nghỉ (12:59) |
| --- | --- | --- | --- |
| User có item | 100 / 100 | 100 / 100 | 100 / 100 |
| Dòng log cuối, sau `run_id` (s) | 33,5 | 13,9 | 45,2 |
| Execution environment / cold start | 8 / 8 | 7 / 0 | 10 / 10 |
| Init của worker, trung vị (ms) | 8 711 | | 8 657 |
| `processMs` trung vị / p95 / lớn nhất (ms) | 233 / 1 506 / 3 527 | 192 / 1 206 / 3 831 | 239 / 1 599 / 4 805 |

Lần chạy 12:59 theo từng model: v1 82 user, `processMs` trung vị 228 ms, p95 1 570 ms; v3 18 user, 318 ms, 2 049 ms. Tỉ lệ user chạy trên challenger 0,18 (lần 12:09: 0,17). Không user nào chạy lại, DLQ rỗng.

**Output cho thấy:**

- Thời gian một lần chạy do cold start của worker quyết định: tổng `processMs` của 100 user là 48 giây, tức khoảng 10 giây trên 5 slot, nhưng khi mọi environment đều lạnh thì item đầu tiên có sau 10,7 giây và lần chạy mất 48,7 giây.
- Event source mapping tăng số lần gọi dần: 20 giây đầu chỉ 1–2 user chạy cùng lúc, sau đó lên 4–5 khi các environment mới qua pha init (hình trái, đường xám).
- Canary áp lên lần chạy như với job: 17–18% user chạy bằng model của challenger, quanh `canary_weight` 20%.

**⇒** Một lần chạy cho vài trăm user mất từ vài chục giây tới khoảng một phút; muốn nhanh hơn thì tăng `precompute_max_concurrency`, không phải tăng RAM. Không phải dọn gì sau lần chạy: message đã xoá hết, item cũ bị thay.

### P2. Đọc kết quả lưu sẵn

**Xét:** một lần đọc khi reader lạnh; 100 user có item và 30 user ngoài nhóm, tuần tự; 500 lần đọc user có item với 10 luồng.

| | n | Trung vị (ms) | p95 (ms) | Lớn nhất (ms) |
| --- | --- | --- | --- | --- |
| Client: lần gọi đầu (reader lạnh) | 1 | 3 885 | | |
| Client: có item, tuần tự | 100 | 313 | 859 | 2 277 |
| Client: không có item (`404`), tuần tự | 30 | 358 | 843 | 1 151 |
| Client: có item, 10 luồng | 500 | 259 | 823 | 5 069 |
| Reader: thời gian chạy, environment ấm | 622 | 16 | 31 | 51 |
| Reader: init | 9 | 1 211 | 1 541 | 1 587 |

Reader dùng 9 execution environment (9 cold start), RAM cao nhất 114 / 256 MB. 10 luồng đạt 26 request/giây, mọi request trả 200.

**Output cho thấy:**

- Reader chạy 16 ms; phía client 260–360 ms ở trung vị là mạng và API Gateway. Init của reader 1,2 giây, so với 8,7 giây của function có model.
- Ở một lần chạy notebook trước, 10 luồng đạt khoảng 50 request/giây và 80 / 500 request nhận `429` mà không tới reader (số dòng `precomputed_lookup` bằng số request không bị `429`): throttling của stage (30 request/giây, burst 60) áp lên cả lần đọc.

**⇒** Trần số lần đọc là throttling của HTTP API, dùng chung với sync, không phải reader (9 / 20 slot). Nâng `throttle_rate` là điều kiện trước khi nâng `reader_reserved_concurrency`.

### P3. Fallback sync và ghi kết quả của sync

**Xét:** 20 user ngoài nhóm và chưa có item, tuần tự: `GET`, `POST` sync, chờ 1 giây, `GET`.

![Đọc kết quả lưu sẵn so với gọi sync](../images/precompute_read_latency.png)

| | n | Trung vị (ms) | p95 (ms) |
| --- | --- | --- | --- |
| `GET` trước sync (`404 not_precomputed`) | 20 | 330 | 660 |
| `POST` sync, function API ấm | 17 | 678 | 2 526 |
| `POST` sync, environment mới | 3 | 8 733–14 747 | |
| `GET` sau sync (200, `source = sync`) | 20 | 350 | 2 376 |

**Output cho thấy:**

- 20 / 20 user đi đúng đường: `404` → `POST` 200 → `GET` 200 với `source = sync`; item mang model của version đã trả response (16 user v1, 4 user v3).
- Phía client, `GET` nhanh hơn `POST` sync khoảng 2 lần ở trung vị; phía server, reader chạy 16 ms còn function API 288 ms (tính tiền), trên 256 MB thay cho 2 048 MB. Lần `POST` rơi vào environment mới chờ 8,7–14,7 giây; lần `GET` không bao giờ phải chờ nạp model.

**⇒** User ngoài nhóm chờ sync một lần; những lần mở app sau trong 7 ngày đọc kết quả của chính lần sync đó.

### P4. Chi phí

**Xét:** giá của `ap-southeast-1` từ AWS Price List API; thời gian tính tiền từ `platform.report`; cỡ item trong bảng; metric SQS của hàng đợi tính sẵn trong lần chạy và trong 25 phút không có message trước đó.

| Mục | Số đo | USD |
| --- | --- | --- |
| Một lần chạy 100 user, worker lạnh | Worker 0,0035; dispatcher 0,00001; 100 lần ghi DynamoDB (1 WRU mỗi item 598–697 byte) 0,00007; SQS 0,0001 | 0,0037 |
| 1 triệu lần đọc kết quả lưu sẵn | Reader 17 ms × 256 MB, API Gateway, 0,5 RRU | 1,58 (1,25 là API Gateway) |
| 1 triệu request sync (có ghi item) | Function API 288 ms × 2 048 MB, API Gateway, 1 WRU | 9,84 |
| Long polling khi không chạy | 75 lần nhận rỗng mỗi 5 phút (như hàng đợi job), 648 nghìn request / tháng | 0,26 / tháng |
| Lưu trữ | Vài trăm item × ~0,6 KB | 0 (25 GB đầu miễn phí) |
| Alarm thêm vào | `geolife-precompute-dlq`, `geolife-reader-{errors,throttles}`, `geolife-dispatch-errors` | 0,40 / tháng |

**Output cho thấy:** chi phí cố định của luồng là long polling của hàng đợi tính sẵn và 4 alarm, khoảng 0,7 USD / tháng; một lần chạy và các lần đọc tính theo lượng dùng và rẻ hơn sync nhiều lần trên mỗi request.

**⇒** Mở rộng nhóm tính sẵn lên toàn bộ 546 user tốn khoảng 0,02 USD mỗi lần chạy; chi phí của luồng nằm ở phần cố định, không ở số user.
