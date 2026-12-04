# Job dự đoán bất đồng bộ: SQS, worker Lambda, DynamoDB

Endpoint sync (`POST /v1/users/{id}/predictions`) chạy model ngay trong request: client giữ kết nối tới khi có kết quả, và API Gateway cắt request ở 30 giây. Endpoint async chỉ nhận job rồi trả `202` ngay; model chạy ở một function khác (worker), client đọc kết quả sau. Trang này mô tả thiết kế, các trường hợp lỗi và cách kiểm. Contract của hai endpoint nằm trong [`docs/openapi.yaml`](../../../openapi.yaml).

## 1. Luồng

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as API Gateway
  participant A as Lambda geolife-api (alias live)
  participant D as DynamoDB geolife-jobs
  participant Q as SQS geolife-jobs
  participant W as Lambda geolife-worker (alias live)
  participant S as S3 (điểm, model)

  C->>G: POST /v1/users/83/prediction-jobs
  G->>A: event
  A->>S: user 83 có file điểm không (HEAD)
  A->>D: PutItem job queued
  A->>Q: SendMessage {"job_id"}
  A-->>C: 202, job_id, Location: /v1/jobs/<id>
  Q->>W: event source mapping (long polling) gọi worker, batch 1
  W->>D: UpdateItem có điều kiện: queued → running, stage = waiting_model, model_version
  W->>W: chờ model (lâu khi environment mới khởi động)
  W->>D: stage = reading_points
  W->>S: đọc điểm của user
  W->>D: stage = predicting
  W->>W: model.predict
  W->>D: UpdateItem: succeeded + result
  W-->>Q: batchItemFailures rỗng → Lambda xoá message
  loop tới khi succeeded / failed
    C->>G: GET /v1/jobs/<id>
    G->>A: event
    A->>D: GetItem (ConsistentRead)
    A-->>C: 200 job
  end
```

- **API kiểm trước khi nhận job:** tham số thời gian sai (`400`) và user không tồn tại (`404`) trả ngay, không tạo job và không có message. `no_points` chỉ biết khi đã đọc điểm, nên job đó kết thúc ở `failed`.
- **API không cần model để nhận job:** trong lúc model của environment còn đang nạp, endpoint sync trả `503 model_unavailable` nhưng endpoint job vẫn trả `202`.
- **Model của job chọn lúc worker nhận job:** event source mapping gọi alias `live` của worker, alias chia `canary_weight` % số job sang hộp của `@challenger`. Job còn trong hàng đợi lúc promote chạy bằng model mới; `model_version` của job là registry version của lần chạy gần nhất. Thiết kế canary ở [`deploy_strategies.md`](../release/deploy_strategies.md) mục 3.
- **Cùng kết quả với sync:** worker gọi `service.predict_user`, đúng hàm mà endpoint sync gọi, trên cùng nguồn điểm. Kết quả lưu dạng chuỗi JSON nên số thực giữ nguyên (kiểu Number của DynamoDB đọc ra `Decimal`).

## 2. Chọn thành phần

| Việc | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Hàng đợi | SQS + event source mapping của Lambda | Gọi Lambda bất đồng bộ (`InvocationType=Event`), Step Functions | Thấy được độ sâu hàng đợi, số lần thử và DLQ; Lambda tự lấy message và không chạy gì khi hàng đợi rỗng. Hàng đợi của Lambda async không xem được độ sâu và chỉ thử lại tối đa 2 lần; Step Functions thừa cho một bước |
| Trạng thái job | DynamoDB on-demand | Object JSON trên S3 | Đọc / ghi theo khoá trong vài ms; ghi có điều kiện chặn xử lý trùng; TTL tự xoá job cũ; không tính tiền khi rảnh. Trên S3 phải tự làm compare-and-swap theo ETag |
| Worker | Function riêng, cùng image, handler `geolife_api.lambda_handlers.worker` | Dùng chung function API | Timeout, concurrency và quyền riêng (worker không cần `sqs:SendMessage`, API không cần `ReceiveMessage`); job dồn không chiếm concurrency của API |
| Lấy kết quả | Client poll `GET /v1/jobs/{id}` | Webhook, WebSocket | Không phải giữ endpoint ở phía client; đủ cho job vài giây |

## 3. Trạng thái và tiến độ của job

```
queued ──claim──▶ running ──finish──▶ succeeded | failed
  ▲                  │
  └─────requeue──────┘   lỗi tạm thời, còn lần thử
queued | running ──fail_abandoned──▶ failed (worker_crashed)   lần nhận dư, không lần chạy nào ghi được kết quả
```

**Tiến độ.** Trong lúc `running`, `stage` là bước đang chạy và `stage_started_at` là lúc bước đó bắt đầu; `GET /v1/jobs/{id}` đọc thẳng item nên thấy bước mới ngay ở lần đọc sau.

| `stage` | Bước | Thường mất |
| --- | --- | --- |
| `waiting_model` | Chờ model của environment sẵn sàng; `claim` ghi bước này trong cùng lần ghi | ~0 khi worker ấm; tới hàng chục giây khi environment mới khởi động |
| `reading_points` | Kiểm user, đọc file điểm trên S3 | 0,04–1 giây |
| `predicting` | Chạy model | 0,3–4,6 giây |

Lỗi ghi kèm bước xảy ra lỗi (`error.stage`). Sau lỗi tạm thời, job về `queued` và giữ `error` của lần vừa chạy cùng `next_retry_at` (lúc lần thử sau được giao); `claim` của lần sau xoá cả hai. Khi job chưa xong, response có header `Retry-After` (số giây tới `next_retry_at`, không thì 1). Mỗi job tốn thêm 2 lần ghi DynamoDB (`reading_points`, `predicting`). Lịch sử từng lần thử không lưu trong job; log JSON của worker trên CloudWatch có đủ (`jobId`, `attempt`, `stage`, `errorCode`).

Theo dõi một job: `make aws-job U=153 ARGS="--poll 0.2"` in một dòng mỗi khi `status`, `stage`, `attempts` hoặc lỗi đổi; bước ngắn hơn khoảng poll thì không thấy.

Đo ngày 2026-12-03, image `c388ee3c8a70`, user 153 (2 156 929 điểm), poll 0,2 giây, ngay sau khi worker nhận image mới. Số là giây kể từ lúc gửi job (phía client):

| Lần | `queued` | `waiting_model` | `reading_points` | `predicting` | `succeeded` |
| --- | --- | --- | --- | --- | --- |
| Đầu tiên, environment mới | 0,36 | 19,26 | 33,32 | 34,71 | 38,34 |
| Ngay sau đó, worker ấm | | | 0,46 | 1,98 | 5,20 |

**Output cho thấy:** ở lần đầu, job đứng ở `queued` 18,9 giây vì Lambda chạy pha init của environment mới trước khi gọi worker, rồi đứng ở `waiting_model` 14 giây chờ model nạp xong; đọc điểm và chạy model chỉ mất 5 giây. Khi worker ấm, `waiting_model` ngắn hơn khoảng poll nên không thấy. Cả hai job khớp response sync.

| Bước | Ai | Điều kiện ghi (DynamoDB `ConditionExpression`) |
| --- | --- | --- |
| Tạo `queued` | API | `job_id` chưa tồn tại |
| `claim`: → `running`, `attempts + 1`, `started_at`, `stage = waiting_model`; xoá `error`, `next_retry_at` | Worker | `status = queued`, hoặc `status = running` và `started_at` cũ hơn `JOB_STALE_S` (120 giây) |
| `set_stage`: `stage`, `stage_started_at` | Worker | `status = running` và `attempts` bằng số của lần claim |
| `finish`: → `succeeded` + `result`, hoặc `failed` + `error` | Worker | Như `set_stage` |
| `requeue`: → `queued` + `error` + `next_retry_at` | Worker | Như `set_stage` |
| `fail_abandoned`: → `failed` + `error` (`worker_crashed`, `stage` cuối cùng đã ghi) | Worker, ở lần nhận dư | `attempts` như lúc đọc, và `status = queued` hoặc `running` cũ hơn `JOB_STALE_S` |
| `fail_queued`: → `failed` | API, khi ghi được job nhưng không gửi được message | `status = queued` |

**Vì sao cần điều kiện.** SQS giao message *ít nhất một lần*: cùng một message có thể đến worker hai lần, và message cũng hiện lại khi worker chạy quá visibility timeout. `claim` chỉ thành công một lần cho mỗi lần chạy, nên lần giao trùng không chạy lại model. Điều kiện `attempts` ở `set_stage` / `finish` chặn trường hợp một worker bị coi là đã dừng (job được claim lại sau 120 giây) vẫn ghi đè tiến độ hay kết quả của lần chạy sau; `set_stage` không ghi được thì lần chạy cũ dừng luôn, không chạy model.

**Item trong bảng `geolife-jobs`:**

| Thuộc tính | Kiểu | Ghi chú |
| --- | --- | --- |
| `job_id` | S | Khoá chính, UUID v4 |
| `status` | S | `queued` \| `running` \| `succeeded` \| `failed` |
| `user_id`, `start`, `end` | N, S, S | Tham số của request; `start` / `end` chỉ có khi client gửi |
| `created_at`, `started_at`, `finished_at` | S | `2026-11-27T03:00:00.123Z`; độ dài cố định nên so sánh chuỗi đúng thứ tự thời gian |
| `attempts` | N | Số lần đã claim |
| `stage`, `stage_started_at` | S, S | Bước đang chạy và lúc bắt đầu; chỉ có khi `running` |
| `next_retry_at` | S | Lúc lần thử sau được giao; chỉ có khi `queued` sau lỗi tạm thời |
| `result`, `error` | S | Chuỗi JSON: `UserPrediction` / `{code, message, stage}` |
| `expires_at` | N | Epoch giây, `created_at` + 7 ngày; cột TTL, DynamoDB xoá item trong vòng vài ngày sau mốc này |

## 4. Lỗi và thử lại

| Trường hợp | Job | Message | Ví dụ |
| --- | --- | --- | --- |
| Thành công | `succeeded` | Xoá | |
| Lỗi của input | `failed` ngay, `attempts = 1`, `error.stage = reading_points` | Xoá | `no_points`; user bị xoá sau khi gửi job (`user_not_found`) |
| Lỗi tạm thời, lần nhận thứ n < 3 | Về `queued` + `error` (kèm `stage`) + `next_retry_at` | Hiện lại sau `n × 30` giây (worker đặt visibility timeout của message) | Không đọc được S3 (`data_unavailable` @ `reading_points`), không nạp được model (`model_unavailable` @ `waiting_model`), exception lạ (`internal_error`) |
| Lỗi tạm thời ở lần nhận thứ 3 | `failed` với mã lỗi của lần cuối | Hiện lại ngay; lần nhận thứ 4 không chạy model, job giữ nguyên; lần nhận kế tiếp vượt `maxReceiveCount = 4` nên SQS chuyển vào DLQ | |
| Worker bị dừng giữa chừng (timeout 90 giây, hết RAM), còn lần chạy | Ở `running` với `stage` cuối cùng đã ghi | Hiện lại sau visibility timeout (540 giây); lần nhận sau claim lại vì `running` đã quá 120 giây | |
| Worker bị dừng ở cả 3 lần chạy | Lần nhận thứ 4: `failed`, `error = {worker_crashed, stage}` | Hiện lại ngay rồi vào DLQ | Job lớn hơn timeout của worker, hết RAM |
| Message trùng, job đã xong hoặc không tồn tại | Không đổi | Xoá | |
| Body không có `job_id` | | Đi hết 3 lần nhận rồi vào DLQ | Message gửi tay sai định dạng |
| Không đọc / ghi được bảng job | Chưa biết | Hiện lại sau visibility timeout | |

Worker báo message cần giao lại bằng `{"batchItemFailures": [{"itemIdentifier": <messageId>}]}` (`function_response_types = ["ReportBatchItemFailures"]`); record không nằm trong danh sách thì Lambda xoá khỏi hàng đợi. Lỗi tạm thời không raise exception ra ngoài handler: raise thì cả batch bị coi là lỗi và Lambda ghi lần gọi đó là `Errors`.

**Lần nhận dư.** Hàng đợi cho nhận 4 lần trong khi worker chỉ chạy 3 lần. Lần thứ 4 không chạy model: nếu job còn `queued` hoặc `running` quá 120 giây (không lần chạy nào ghi được kết quả), worker ghi `failed / worker_crashed` kèm `stage` cuối cùng đã ghi; rồi message vào DLQ để xem lại. Không có lần này thì worker bị dừng ở cả 3 lần sẽ để job ở `running` tới khi hết hạn. Worker bị dừng thì client biết `failed` sau khoảng 3 × 540 giây (visibility timeout), lâu nhất trong các trường hợp lỗi.

## 5. Cấu hình

| Giá trị | Mặc định | Ở đâu | Vì sao |
| --- | --- | --- | --- |
| Timeout của worker | 90 giây | `worker_timeout` | User lớn nhất chạy ~4,6 giây khi ấm; job đầu tiên ngay sau khi đổi image mất 42,7 giây (mục 6). Thấp hơn thì worker bị dừng được phát hiện sớm hơn (visibility timeout tỉ lệ theo) |
| Visibility timeout | 540 giây | `6 × worker_timeout` | Khuyến nghị của AWS khi Lambda đọc SQS: message không hiện lại trong lúc worker còn chạy, kể cả khi event source mapping thử lại lần gọi bị throttle |
| Số lần chạy | 3 | `job_max_receives`, cũng là `JOB_MAX_RECEIVES` của worker | Worker biết lần nhận nào là lần chạy cuối để ghi `failed` |
| `maxReceiveCount` | 4 | `job_max_receives + 1` | Lần nhận dư ghi `worker_crashed` (mục 4) |
| Chờ giữa các lần thử | 30, 60 giây | `job_retry_delay_s` | Lỗi tạm thời của S3 / model thường hết sau vài chục giây; không phải chờ cả visibility timeout |
| Job được claim lại sau | 120 giây | `worker_timeout + 30` (`JOB_STALE_S`) | Lớn hơn timeout của worker: lần chạy cũ chắc chắn đã dừng |
| `batch_size` | 1 | Event source mapping | Mỗi lần gọi một job; lỗi của job này không làm job khác phải giao lại |
| `maximum_concurrency` | 10 | `worker_max_concurrency` | Trần số worker chạy cùng lúc, thấp hơn reserved concurrency của API (30): khi tải dồn, job chờ trong hàng đợi thay vì chiếm concurrency của tài khoản, và thời gian chờ trong hàng đợi lộ rõ khi so với sync |
| RAM của worker | 2 048 MB | `worker_memory` | Như function API ([`sizing.md`](../serving/sizing.md)) |
| Giữ message | 4 ngày (hàng đợi), 14 ngày (DLQ) | `async.tf` | Message gửi lúc `make aws-pause` còn nằm lại để xử lý khi bật lại |
| TTL của job | 7 ngày | `job_ttl_days` (`JOB_TTL_DAYS` của API) | |

## 6. Chạy và kiểm

**Test** (moto giả DynamoDB và SQS, không gọi AWS): `uv run pytest tests/api/test_jobs.py`.

| Test | Kiểm |
| --- | --- |
| `test_submit_*`, `test_get_job`, `test_jobs_not_configured` | Mã trả về, header `Location`, job và message chỉ được tạo khi request hợp lệ; không gửi được message thì job `failed` |
| `test_job_result_matches_sync_response` | `result` của job bằng đúng response sync |
| `test_duplicate_message_runs_model_once` | Cùng message giao hai lần, và một message khác mang cùng `job_id`: model chạy một lần |
| `test_transient_error_is_retried_then_succeeds` | Lỗi đọc điểm lần đầu: job về `queued`, lần sau `succeeded` với `attempts = 2` |
| `test_job_fails_into_dlq_after_max_receives`, `test_model_unavailable_is_retried` | Lỗi mãi: 3 lần nhận, job `failed`, message nằm trong DLQ |
| `test_input_error_fails_without_retry` | `no_points`: `failed` sau 1 lần, không vào DLQ |
| `test_stale_running_job_is_claimed_again` | Claim lại sau 150 giây; lần chạy cũ ghi muộn bị từ chối |
| `test_stage_follows_each_step` | `stage` trong bảng lúc chờ model, đọc điểm, chạy model; job xong thì không còn `stage` |
| `test_running_job_shows_stage_and_retry_after` | `GET` trả `stage`, `stage_started_at`, header `Retry-After` khi chưa xong |
| `test_retry_keeps_error_and_next_retry_at` | Sau lỗi tạm thời: `queued`, `error.stage`, `next_retry_at` sau 30 giây, `Retry-After`; lần claim sau xoá chúng |
| `test_worker_stopped_on_every_attempt_marks_job_crashed` | Worker bị dừng ở cả 3 lần sau khi ghi `predicting`: lần nhận thứ 4 ghi `worker_crashed @ predicting`, model không chạy, message vào DLQ |
| `test_crashed_mark_does_not_touch_a_running_attempt` | Lần chạy còn trong hạn thì không bị đánh dấu `worker_crashed` |
| `test_attempt_that_lost_its_claim_stops_before_model` | Lần chạy bị lần sau claim lại thì dừng ở bước kế tiếp, không chạy model |
| `test_lambda_worker_handler` | Handler `worker` dựng từ biến môi trường như trên Lambda; `model_version` lấy từ `MODEL_URI` |
| `test_job_records_model_version_of_worker` | Job ghi registry version của worker khi claim; chưa chạy thì không có `model_version` |
| `test_retry_runs_model_of_worker_that_receives_it` | Lần thử lại do worker của model khác nhận (alias đổi giữa hai lần): job chạy model đó, `model_version` theo lần cuối |

**Trên AWS:**

```bash
make aws-job U=83                                  # gửi, poll, in các mốc thời gian, so với response sync
make aws-smoke                                     # có thêm POST /prediction-jobs (202) và GET job lạ (404)
API_URL=$(make -s aws-url) uv run pytest -m integration   # contract của mọi endpoint, job khớp sync
make aws-dlq                                       # số message trong hàng đợi và DLQ
make aws-canary-check-async N=40                   # job chia theo canary_weight giữa hai model
```

Kiểm message trùng và DLQ: gửi thẳng vào hàng đợi bằng `aws sqs send-message` (cần `sqs:SendMessage`, profile admin có quyền này) một message mang `job_id` của job đã `succeeded`, một message không phải JSON và một message mang `job_id` không có trong bảng, rồi đọc log của worker và `make aws-dlq`.

### Kết quả trên AWS

Đo ngày 2026-11-30, image `0d994cf406c3`, worker chạy registry v1 (`stay_point` v1), 2 048 MB.

**Một job mỗi user** (`make aws-job`, worker đã ấm):

| User | Số điểm | Nhận `202` (ms) | Chờ trong hàng đợi (s) | Xử lý (s) | Tổng phía server (s) | Phía client, poll 0,5 giây (s) | So với sync |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 83 (trung vị) | 34 960 | 243 | 0,04 | 0,30 | 0,34 | 0,90 | Khớp |
| 14 (phân vị 90) | 388 211 | 260 | 0,06 | 0,79 | 0,84 | 1,51 | Khớp |
| 153 (lớn nhất) | 2 156 929 | 178 | 0,04 | 4,61 | 4,65 | 4,85 | Khớp |

Khi worker ấm và hàng đợi rỗng, event source mapping giao message sau khoảng 0,05 giây; phần chênh giữa phía client và phía server là khoảng poll.

**Message trùng, message hỏng, job lạ:**

| Gửi | Worker | Kết quả |
| --- | --- | --- |
| `job_id` của job 83 đã `succeeded` | Log `skipped: not claimable`, chạy 9 ms | Item không đổi (`attempts = 1`); model không chạy lại |
| `khong-phai-json` | Log `has no job_id` 3 lần trong cùng một giây (visibility 0 sau mỗi lần) | Vào DLQ sau lần nhận thứ 3; `make aws-dlq` báo 1 message |
| `job_id` không có trong bảng | Log `skipped` | Message bị xoá, không vào DLQ |

Message hỏng của lần kiểm này nằm lại trong DLQ tới khi hết 14 ngày giữ.

**Cold start ngay sau khi đổi image.** Lần init đầu của function API và của worker trên image mới đều chạm trần 10 giây của pha init: import mất 16,7 giây ở worker (4,3 giây ở environment dựng sau đó), vì Lambda tải dần các lớp của image mới trong lần đầu. Hệ quả khác nhau ở hai đường:

- Sync: hai request đầu (`/v1/health`, `POST /predictions`) bị API Gateway cắt ở 30 giây (`503`), một request khác chờ model 15,2 giây.
- Async: job đầu tiên chạy 42,7 giây (gồm cả init lại trong lần gọi), vẫn dưới timeout của worker (lúc đo là 120 giây, nay 90 giây), nên `succeeded` ở lần thử đầu; client chỉ thấy job chờ lâu hơn.

**Long polling khi rảnh.** Metric `NumberOfEmptyReceives` của hàng đợi, các khung 5 phút từ 14:15 tới 14:35 (giờ Việt Nam, hàng đợi gần như rỗng): 67–115 lần nhận rỗng, tức khoảng 20–33 nghìn request mỗi ngày, 0,6–1 triệu request mỗi tháng, khoảng 0,25–0,4 USD/tháng theo đơn giá 0,4 USD/triệu request. `make aws-pause` tắt event source mapping nên dừng luôn phần này.
