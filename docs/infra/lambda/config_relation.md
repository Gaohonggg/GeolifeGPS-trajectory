# Cấu hình và quan hệ hạ tầng AWS

Nguồn: [`infra/`](../../../infra) (ba stack `bootstrap`, `foundation`, `app`) và [`Makefile`](../../../Makefile). Các giá trị dưới đây là giá trị code đang khai báo. Sơ đồ và các luồng: [`overview.md`](overview.md); các concept (version, alias, quyền, throttling…): [`knowledges.md`](knowledges.md).

| Mục | Nội dung |
| --- | --- |
| 1 | Stack, state, cấu hình chung |
| 2 | `bootstrap`: bucket state |
| 3 | `foundation`: bucket artifacts, ECR, budget, output |
| 4–7 | `app`: function API, quyền, alias, HTTP API |
| 8 | `app`: job bất đồng bộ (DynamoDB, SQS, function worker) |
| 9 | `app`: data source và local |
| 10 | Biến của `app` và file tfvars |
| 11 | Output của `app` |
| 12 | Ai gọi ai, bằng quyền gì |
| 13 | Makefile: các lệnh AWS |
| 14 | `app`: cảnh báo và dashboard (SNS, alarm, dashboard) |
| 15 | `app`: job drift (function, lịch chạy, alarm, baseline) |
| 16 | `app`: kết quả lưu sẵn (bảng, hàng đợi tính sẵn, dispatcher, reader) |

## 1. Stack, state, cấu hình chung

| Stack | Tạo gì | State lưu ở đâu |
| --- | --- | --- |
| `bootstrap` | Bucket `geolife-<account_id>-tfstate` | Local: `infra/bootstrap/terraform.tfstate` (bucket chưa tồn tại lúc tạo) |
| `foundation` | Bucket artifacts, ECR, budget | `foundation/terraform.tfstate` trong bucket trên |
| `app` | Function, alias, Function URL, HTTP API, role, log group | `app/terraform.tfstate` |

Stack `app` đọc output của `foundation` qua `terraform_remote_state`, nên người chạy Terraform cần quyền đọc bucket state.

| Cấu hình chung | Giá trị |
| --- | --- |
| Terraform | `>= 1.10` |
| AWS provider | `hashicorp/aws ~> 6.0` (từ 6.0 tới dưới 7.0) |
| Backend (trừ `bootstrap`) | S3; `use_lockfile = true` (khoá state bằng file `.tflock` trong bucket, không cần DynamoDB); `encrypt = true`. Tên bucket truyền lúc `make tf-init S=<stack>` |
| Region | `ap-southeast-1` (biến `region` của mọi stack; `AWS_REGION` của Makefile cho backend và lệnh `aws`) |
| Default tags | `Project = geolife`, `Stack = <tên stack>` |
| Tên dùng chung | `local.name = "geolife"` |
| Profile | `AWS_PROFILE = geolife-dev` (Makefile; đổi bằng `make <lệnh> AWS_PROFILE=…`) |

`var.region` của provider và region của backend là hai cấu hình riêng; đổi region phải đổi cả hai.

## 2. `bootstrap`: bucket state

| Cấu hình | Giá trị |
| --- | --- |
| Bucket | `geolife-<account_id>-tfstate` |
| Versioning | Bật: khôi phục được state về bản trước khi state hỏng hay bị ghi nhầm |
| Chặn public | Cả bốn cờ bật |
| Mã hoá | SSE-S3 (`AES256`) |
| Lifecycle | Bản cũ (noncurrent) xoá sau 90 ngày |

Mất file state local của `bootstrap` thì nhập lại: `terraform -chdir=infra/bootstrap import aws_s3_bucket.state geolife-<account_id>-tfstate`.

## 3. `foundation`: bucket artifacts, ECR, budget

### Bucket `geolife-<account_id>-artifacts`

```text
geolife-<account_id>-artifacts
├── data/preprocess/v_<n>/            output của preprocess
├── data/serving/v_<n>/               điểm theo user cho API (make aws-export-points)
│   ├── points/user=<id>.parquet
│   └── manifest.json
└── models/<model>/v=<n>/             bản phát hành bất biến của registry version n (geolife.publish)
    ├── model/                        thư mục MLflow model: code thuật toán, config, signature
    └── manifest.json                 ghi sau cùng: có manifest là bản phát hành đã đủ file
```

| Cấu hình | Giá trị |
| --- | --- |
| Versioning | Bật |
| Chặn public | Cả bốn cờ bật |
| Mã hoá | SSE-S3 (`AES256`) |
| Bucket policy | Từ chối mọi request không qua TLS (`aws:SecureTransport = false`) |
| Lifecycle | Bản cũ (noncurrent) xoá sau 30 ngày; multipart upload dở dang dọn sau 7 ngày; `exports/` hết hạn sau 90 ngày |
| `models/` | Không có rule xoá bản hiện hành: version đã phát hành luôn còn để rollback |

Mọi đường dẫn gắn với số version; vai trò của version (alias) chỉ nằm trên registry và trong tfvars của stack `app`.

### ECR `geolife-api`

| Cấu hình | Giá trị |
| --- | --- |
| Tag | Git SHA 12 ký tự; `IMMUTABLE` (không ghi đè được tag đã có) |
| Scan on push | Bật |
| Lifecycle | Giữ 5 image có tag mới nhất; manifest không tag xoá sau 7 ngày |
| `force_delete` | `true` (destroy được repo khi còn image) |

Mỗi Lambda version ghim image theo digest. Image bị lifecycle xoá thì Lambda version dùng nó không chạy được nữa, nên chỉ rollback được về các version có image nằm trong 5 build gần nhất.

### Budget

| Cấu hình | Giá trị |
| --- | --- |
| Tên | `geolife-monthly`, `COST`, `MONTHLY`, USD |
| Ngưỡng | `monthly_budget_usd = 20` |
| Thông báo | Email tới `alert_email` khi chi phí thực tế vượt 50% và 100% |
| Credit, refund | Không tính (`include_credit = false`): chi phí trước khi trừ credit |

Budget chỉ gửi email, không dừng tài nguyên; số liệu chi phí trễ khoảng một ngày. `alert_email` đặt trong `infra/foundation/terraform.tfvars` (không commit; mẫu ở `terraform.tfvars.example`).

### Output

| Output | Stack `app` dùng để |
| --- | --- |
| `artifacts_bucket`, `artifacts_bucket_arn` | Dựng `MODEL_URI`, `POINTS_URI`; giới hạn quyền S3 của role |
| `ecr_repository_url` | Tìm image mới nhất và ghim theo digest |
| `region`, `account_id` | |

## 4. `app`: function `geolife-api`

Nguồn: [`infra/app/function.tf`](../../../infra/app/function.tf), [`main.tf`](../../../infra/app/main.tf).

| Cấu hình | Giá trị | Vì sao |
| --- | --- | --- |
| Loại | Container image, `arm64` | Thư viện vượt 250 MB của gói zip; Graviton rẻ hơn x86 cùng RAM |
| Image | `<ecr_repository_url>@<digest>` của image mới nhất trong ECR (`data.aws_ecr_image`, `most_recent = true`) | Ghim theo digest: mỗi Lambda version ghi đúng một image |
| `image_config` | `entry_point = ["python", "-m", "awslambdaric"]`, `command = ["geolife_api.lambda_handlers.api"]` | Cùng giá trị với `ENTRYPOINT` / `CMD` của image; khai báo ở đây để function khác dùng cùng image với handler khác |
| RAM | `api_memory = 2048` MB (~1,15 vCPU) | Request lớn nhất dùng 1,5 GB ([`sizing.md`](serving/sizing.md)) |
| Timeout | `api_timeout = 29` giây | Dưới 30 giây của API Gateway, để request quá hạn được ghi lỗi ở Lambda |
| Reserved concurrency | `api_reserved_concurrency = 30`; 0 khi `paused = true` | Trần số request chạy cùng lúc, tức trần chi phí mỗi giờ |
| `publish` | `true` | Mỗi lần cấu hình (`$LATEST`) đổi, Lambda đóng một version mới bất biến |
| Ngoài VPC | Không khai báo `vpc_config` | Function đọc S3 qua endpoint công khai của AWS, không cần NAT hay VPC endpoint |

**Biến môi trường** (của `$LATEST`; mỗi Lambda version giữ bản chụp của nó):

| Biến | Giá trị | Đặt ở |
| --- | --- | --- |
| `MODEL_URI` | `s3://<bucket>/models/geolife_home_office/v=<latest_model_version>/model` | Terraform; `latest_model_version` do `make aws-promote` ghi |
| `POINTS_URI` | `s3://<bucket>/data/serving/v_<data_version>` (`data_version = 2`) | Terraform |
| `JOBS_TABLE`, `JOBS_QUEUE_URL` | `geolife-jobs`, URL của hàng đợi `geolife-jobs` | Terraform (`async.tf`). Thiếu một trong hai thì endpoint job trả `503 jobs_unavailable` (vd. `make api` ở local) |
| `JOB_TTL_DAYS` | `job_ttl_days = 7` | Terraform |
| `INIT_BUDGET_S` | Không đặt, mặc định 8,5 giây (`geolife_api.config.Settings`) | Code |
| `HOME`, `NUMBA_CACHE_DIR` | `/tmp`, `/tmp/numba` | Image: trên Lambda chỉ `/tmp` ghi được |

**Log:**

| Cấu hình | Giá trị |
| --- | --- |
| Log group | `/aws/lambda/geolife-api`, tạo trước function, retention `api_log_retention_days = 30` |
| Định dạng | `JSON`: dòng `platform.report` (thời gian, RAM, `initDurationMs`) và log của code truy vấn được bằng Logs Insights |
| Mức log | Ứng dụng `INFO`, hệ thống `INFO` |

## 5. `app`: quyền

Hai loại quyền, trả lời hai câu hỏi khác nhau ([`knowledges.md`](knowledges.md) mục 9).

**Execution role `geolife-api`** (code của function được gọi gì). Trust: `lambda.amazonaws.com`.

| Quyền | Phạm vi | Vì sao |
| --- | --- | --- |
| `s3:GetObject` | `data/serving/*`, `models/geolife_home_office/*` | Đọc điểm và model |
| `s3:ListBucket` | Bucket artifacts, điều kiện `s3:prefix` ∈ {`data/serving/*`, `models/geolife_home_office/*`} | Để S3 trả `404` (không phải `403`) cho user không tồn tại ([`knowledges.md`](knowledges.md) mục 3); MLflow liệt kê thư mục model khi tải |
| `dynamodb:PutItem`, `GetItem`, `UpdateItem` | Bảng `geolife-jobs` | Tạo job, đọc job; `UpdateItem` để đánh dấu `failed` khi không gửi được message |
| `sqs:SendMessage` | Hàng đợi `geolife-jobs` | Gửi `{"job_id"}` |
| `dynamodb:PutItem` | Bảng `geolife-predictions` | Ghi kết quả của request sync không có `start` / `end` |
| `logs:CreateLogStream`, `logs:PutLogEvents` | Log group của function | Ghi log |

Role không ghi được vào bucket: function không sửa được model hay dữ liệu. Hai statement S3 dùng chung với role của worker (`local.read_artifacts`).

**Execution role `geolife-worker`.** Trust: `lambda.amazonaws.com`.

| Quyền | Phạm vi | Vì sao |
| --- | --- | --- |
| `s3:GetObject`, `s3:ListBucket` | Như role `geolife-api` | Đọc điểm và model |
| `dynamodb:GetItem`, `dynamodb:UpdateItem` | Bảng `geolife-jobs` | Claim job, ghi kết quả; không tạo job |
| `sqs:ReceiveMessage`, `DeleteMessage`, `GetQueueAttributes` | Hàng đợi `geolife-jobs`, `geolife-precompute` | Event source mapping dùng quyền của role này để đọc và xoá message |
| `sqs:ChangeMessageVisibility` | Hàng đợi `geolife-jobs`, `geolife-precompute` | Worker đặt lại visibility để lần thử sau đến sau 30 / 60 giây |
| `dynamodb:PutItem` | Bảng `geolife-predictions` | Ghi kết quả tính sẵn |
| `logs:CreateLogStream`, `logs:PutLogEvents` | Log group của worker | Ghi log |

**Resource-based policy của function** (ai được gọi function):

| Statement | Principal | Qualifier | Điều kiện |
| --- | --- | --- | --- |
| `apigw-invoke-live` | `apigateway.amazonaws.com` | `live` | `source_arn = <execution_arn của HTTP API>/*` |

Function URL của alias `challenger` dùng `AWS_IAM`: không có statement cho người ngoài; chỉ identity trong tài khoản có `lambda:InvokeFunctionUrl` (vd. user dev chạy Terraform) gọi được.

## 6. `app`: alias và Function URL

| Alias | Trỏ vào | Chia traffic |
| --- | --- | --- |
| `live` | `live.lambda_version` trong `models.auto.tfvars.json` | Khi `challenger` khác `live` và `canary_weight > 0`: `routing_config.additional_version_weights = { <version của challenger> = canary_weight / 100 }`. Ngược lại không có `routing_config`, 100% vào version của `live` |
| `challenger` | `challenger.lambda_version`; không có thì trùng `live` | Không |

| Function URL | Giá trị |
| --- | --- |
| Gắn vào | Alias `challenger` |
| `authorization_type` | `AWS_IAM`: request phải ký SigV4 (service `lambda`, region `ap-southeast-1`) |
| Invoke mode | `BUFFERED` (trả response một lần) |
| Gọi | `make aws-call-challenger P=<path> [M=GET]` |

Hiện tại: `live` → version 22 (registry v1), chia 20% sang version 23 (registry v3); `challenger` → version 23.

## 7. `app`: HTTP API

Nguồn: [`infra/app/api.tf`](../../../infra/app/api.tf).

| Thành phần | Cấu hình |
| --- | --- |
| API | `geolife-api`, `protocol_type = HTTP` |
| Integration | `AWS_PROXY` tới `invoke_arn` của alias `live`; payload `2.0`; timeout 30 000 ms (tối đa của HTTP API) |
| Route | `$default`: mọi method, mọi path tới FastAPI của function API, nên path lạ trả `404` đúng contract. `GET /v1/users/{userId}/prediction`: tới alias `live` của function reader (mục 16); API Gateway ưu tiên route cụ thể hơn `$default` |
| Stage | `$default` (URL không có tiền tố stage), `auto_deploy = true` |
| Throttling | `throttle_rate = 30` request/giây, `throttle_burst = 60`; vượt thì trả `429` mà không gọi Lambda |
| URL | `https://<api-id>.execute-api.ap-southeast-1.amazonaws.com`; `make aws-url` in ra. Không ghi vào repo |

**Access log** (`/aws/apigateway/geolife-api`, 14 ngày), mỗi request một dòng JSON:

| Trường | Nguồn | Dùng để |
| --- | --- | --- |
| `requestId` | `$context.requestId` | Trùng header `apigw-requestid` của response |
| `status`, `method`, `path`, `time` | | |
| `latencyMs` | `$context.responseLatency` | Tổng thời gian ở API Gateway |
| `integrationMs` | `$context.integrationLatency` | Thời gian chờ Lambda |
| `integrationStatus`, `integrationError` | | Lỗi khi gọi Lambda (vd. thiếu permission) |
| `lambdaRequestId` | `$context.integration.requestId` | Nối sang dòng `platform.report` của function (`canary_check` dùng để biết Lambda version của từng request) |
| `sourceIp`, `responseLength` | | |

## 8. `app`: job bất đồng bộ

Nguồn: [`infra/app/async.tf`](../../../infra/app/async.tf); thiết kế ở [`async_jobs.md`](async/async_jobs.md).

| Tài nguyên | Cấu hình | Vì sao |
| --- | --- | --- |
| DynamoDB `geolife-jobs` | `PAY_PER_REQUEST`, khoá `job_id` (S), TTL theo `expires_at` | Tính tiền theo lần đọc / ghi; job tự xoá sau 7 ngày |
| SQS `geolife-jobs` | Visibility timeout `6 × worker_timeout` = 540 giây; giữ message 4 ngày; `redrive_policy` sang DLQ với `maxReceiveCount = job_max_receives + 1` (4) | Message không hiện lại trong lúc worker còn chạy; lần nhận thứ 4 ghi `worker_crashed` nếu chưa lần chạy nào xong, quá 4 lần nhận thì để riêng ra |
| SQS `geolife-jobs-dlq` | Giữ message 14 ngày | Có thời gian xem lại message lỗi |
| Function `geolife-worker` | Cùng image với API, `command = ["geolife_api.lambda_handlers.worker"]`; `worker_memory = 2048`, `worker_timeout = 90`; reserved concurrency `-1` (không đặt trước), 0 khi `paused = true`; `publish = true` | Mỗi Lambda version chứa một model, như function API |
| Alias `live` của worker | `live.worker_version`; khi `challenger.worker_version` khác và `canary_weight > 0`: `routing_config` chia `canary_weight` % sang version đó | Job đi qua canary cùng tỉ lệ với request |
| Log group `/aws/lambda/geolife-worker` | Retention `api_log_retention_days`, log JSON | |
| Event source mapping | Hàng đợi `geolife-jobs` → alias `live` của worker; `batch_size = 1`; `function_response_types = ["ReportBatchItemFailures"]`; `maximum_concurrency = worker_max_concurrency` (10); `enabled = !paused` | Mỗi lần gọi một job; worker báo message nào cần giao lại; trần số job chạy cùng lúc |

**Biến môi trường của worker:**

| Biến | Giá trị |
| --- | --- |
| `MODEL_URI` | `s3://<bucket>/models/geolife_home_office/v=<latest_model_version>/model`, như function API: mỗi Lambda version giữ model của lúc đóng |
| `POINTS_URI`, `JOBS_TABLE`, `JOBS_QUEUE_URL` | Như function API |
| `JOB_MAX_RECEIVES` | `job_max_receives` (3), số lần chạy; `maxReceiveCount` lớn hơn 1 |
| `JOB_RETRY_DELAY_S` | `job_retry_delay_s` (30): lần thử thứ n sau lỗi tạm thời chờ n × 30 giây |
| `JOB_STALE_S` | `worker_timeout + 30` (120): job `running` lâu hơn thì được claim lại |
| `PREDICTIONS_TABLE`, `PREDICTIONS_TTL_DAYS`, `PRECOMPUTE_QUEUE_URL` | Nhánh tính sẵn: bảng kết quả, TTL của item (7 ngày), hàng đợi tính sẵn (để đặt lại visibility khi thử lại) |

Function API có thêm `PREDICTIONS_TABLE`, `PREDICTIONS_TTL_DAYS`: request sync không có `start` / `end` ghi kết quả vào bảng. Thiếu `PREDICTIONS_TABLE` thì không ghi (vd. `make serve` ở local).

## 9. `app`: data source và local

| Tên | Giá trị |
| --- | --- |
| `data.terraform_remote_state.foundation` | State `foundation/terraform.tfstate` trong bucket `geolife-<account_id>-tfstate` |
| `data.aws_ecr_image.api` | Image mới nhất (`most_recent`) của repo `geolife-api` |
| `local.model_prefix` | `models/geolife_home_office` (`model_name`) |
| `local.points_uri` | `s3://<bucket>/data/serving/v_<data_version>` (hiện là `v_2`) |
| `local.live_version`, `local.challenger_version`, `local.canary` | Version của hai alias và có chia traffic hay không (mục 6) |

## 10. Biến của `app` và file tfvars

| Biến | Mặc định | Đặt ở | Ai sửa |
| --- | --- | --- | --- |
| `latest_model_version` | Bắt buộc | `models.auto.tfvars.json` | `make aws-promote` |
| `live` = `{lambda_version, worker_version, model_version}` | Bắt buộc | `models.auto.tfvars.json` | `make aws-promote` |
| `challenger` = `{lambda_version, worker_version, model_version}` | `null` | `models.auto.tfvars.json` | `make aws-promote` |
| `canary_weight` | 20; phải trong `[0, 100)` | `canary.auto.tfvars` | Sửa tay rồi `make aws-deploy` |
| `paused` | `false` | `pause.auto.tfvars` (không commit) | `make aws-pause` / `aws-resume` |
| `model_name` | `geolife_home_office` | | |
| `data_version` | 2 (`v_1` + user mô phỏng drift) | | |
| `api_memory` | 2 048 | | |
| `api_timeout` | 29 | | |
| `api_reserved_concurrency` | 30 | | |
| `api_log_retention_days` | 30 | | |
| `throttle_rate`, `throttle_burst` | 30, 60 | | |
| `worker_memory`, `worker_timeout` | 2 048, 90 | | |
| `worker_max_concurrency` | 10 | | |
| `job_max_receives` | 3 | | |
| `job_retry_delay_s` | 30 | | |
| `job_ttl_days` | 7 | | |
| `predictions_ttl_days` | 7 | | |
| `precompute_users`, `precompute_seed` | 100, 42 | | |
| `precompute_max_concurrency` | 5 | | |
| `reader_memory`, `reader_reserved_concurrency` | 256, 20 | | |
| `alert_email` | `null` (không gửi email) | `terraform.tfvars` (không commit; mẫu ở `terraform.tfvars.example`) | Sửa tay |
| `alarm_latency_p95_ms` | 10 000 | | |
| `alarm_5xx_rate_pct` | 1 | | |
| `alarm_job_age_s` | 600 | | |
| `drift_enabled` | `true` | | Đặt `false` để tắt lịch chạy job drift |
| `drift_rate_minutes`, `drift_window_minutes`, `drift_lag_s` | 1, 5, 60 | | Cửa sổ đặt cho traffic replay ([`drift.md`](monitoring/drift.md) mục 5) |
| `drift_psi_threshold` | 0,2 | | |
| `drift_memory` | 512 | | |

Terraform tự nạp mọi file `*.auto.tfvars(.json)` trong thư mục stack. `models.auto.tfvars.json` và `canary.auto.tfvars` được commit, nên `git log` của hai file này là lịch sử deploy:

```json
{
  "latest_model_version": 1,
  "live": { "lambda_version": 9, "worker_version": 2, "model_version": 1 },
  "challenger": { "lambda_version": 8, "worker_version": 3, "model_version": 3 }
}
```

`lambda_version` là Lambda version của function API, `worker_version` của function worker. `latest_model_version` là model của `$LATEST` ở cả hai function, tức model mà Lambda version đóng tiếp theo sẽ chứa; nó không quyết định traffic. Traffic chỉ đi theo `live` và `challenger`.

`canary_weight = 100` bị từ chối: chuyển hết traffic sang version mới là chốt canary, làm bằng cách đổi alias trên registry rồi `make aws-promote` ([`deploy_strategies.md`](release/deploy_strategies.md)).

## 11. Output của `app`

| Output | Nội dung | Ai đọc |
| --- | --- | --- |
| `url` | URL của HTTP API, bỏ `/` cuối | `make aws-url`, `aws-smoke`, `canary_check.py` |
| `challenger_url` | Function URL của alias `challenger`, bỏ `/` cuối | `make aws-call-challenger` |
| `live` | `lambda_version`, `worker_version`, `model_version`, `canary_weight` đang áp dụng (0 khi không chia) | `canary_check.py` |
| `challenger` | `lambda_version`, `worker_version`, `model_version` | `canary_check.py` |
| `published_versions` | `{api, worker}`: version vừa đóng từ `$LATEST` của mỗi function | `promote.py` |
| `image`, `function_name`, `api_reserved_concurrency` | | `make aws-resume` đọc `api_reserved_concurrency` |
| `worker_function_name`, `jobs_table` | | |
| `jobs_queue_url`, `jobs_dlq_url` | URL của hàng đợi và DLQ | `make aws-dlq` |
| `jobs_mapping_uuid` | UUID của event source mapping | `make aws-pause` / `aws-resume` |
| `drift_function_name` | Tên function của job drift | `make aws-drift`, `drift.ipynb` |
| `predictions_table`, `precompute_function_name`, `precompute_queue_url`, `precompute_dlq_url` | Bảng kết quả, dispatcher, hàng đợi tính sẵn và DLQ | `scripts/precompute.py` (`make aws-precompute`, `aws-precompute-status`), `precompute.ipynb` |
| `precompute_mapping_uuid` | UUID của event source mapping tính sẵn | `make aws-pause` / `aws-resume` |
| `reader_function_name`, `reader_reserved_concurrency` | | `make aws-resume` đọc `reader_reserved_concurrency` |
| `serving_model_versions` | Model mà reader chấp nhận (mục 16) | `make aws-precompute-status` |

## 12. Ai gọi ai, bằng quyền gì

```mermaid
flowchart LR
  client(["Client"]) -->|"HTTPS, không xác thực<br/>throttling 30/s"| apigw{{"HTTP API"}}
  apigw -->|"Invoke alias live<br/>(resource-based policy apigw-invoke-live)"| fn["geolife-api:live"]
  dev(["Máy dev"]) -->|"SigV4, lambda:InvokeFunctionUrl<br/>(quyền IAM của user dev)"| url["Function URL"] --> chal["geolife-api:challenger"]
  fn & chal -->|"execution role geolife-api<br/>GetObject / ListBucket"| s3[("S3 data/serving · models")]
  fn & chal -->|"execution role<br/>PutLogEvents"| logs[("CloudWatch Logs")]
  fn -->|"execution role geolife-api<br/>PutItem / GetItem / UpdateItem · SendMessage"| jobs[("DynamoDB geolife-jobs · SQS geolife-jobs")]
  jobs -->|"event source mapping<br/>(quyền SQS của role geolife-worker)"| wk["geolife-worker"]
  wk -->|"execution role geolife-worker<br/>GetItem / UpdateItem · GetObject · PutLogEvents"| jobs & s3 & logs
  dev -->|"Terraform, aws CLI, publish<br/>(credential của user dev)"| aws["S3 · ECR · Lambda · API Gateway"]
  sched{{"EventBridge Scheduler"}} -->|"role geolife-drift-scheduler<br/>lambda:InvokeFunction"| drift["geolife-drift"]
  drift -->|"execution role geolife-drift<br/>FilterLogEvents (log của api, worker) · GetObject (baseline)"| logs & s3
  apigw -->|"GET /v1/users/{userId}/prediction<br/>(resource-based policy apigw-invoke-reader)"| rd["geolife-reader:live"]
  rd -->|"execution role geolife-reader<br/>GetItem"| preds[("DynamoDB geolife-predictions")]
  fn & wk -->|"PutItem"| preds
  dev -->|"lambda:InvokeFunction<br/>(make aws-precompute)"| disp["geolife-precompute-dispatch"]
  disp -->|"execution role geolife-precompute-dispatch<br/>GetObject manifest · SendMessage"| pq[["SQS geolife-precompute"]]
  pq -->|"event source mapping<br/>(quyền SQS của role geolife-worker)"| wk
```

Không có access key nào trong image hay biến môi trường: function dùng credential tạm của execution role do Lambda cấp.

## 13. Makefile: các lệnh AWS

| Lệnh | Việc |
| --- | --- |
| `make aws-whoami` | Tài khoản và user đang dùng |
| `make aws-build` | Build `docker/api.Dockerfile` cho `linux/arm64`, không provenance / SBOM (Lambda chỉ nhận image một nền tảng), tag `geolife-api:<git-sha>` |
| `make aws-push` | Build rồi push lên ECR; từ chối khi còn thay đổi chưa commit (tag phải đúng với code) |
| `make aws-export-points` | Dựng `data/serving/v_1/` từ `data/preprocess/v_1/` nếu chưa có, upload, ghi manifest sau cùng; đã có thì không ghi gì |
| `make aws-export-drift-points` | Như trên cho `data/serving/v_2/` (`geolife_ops.drift_scenarios`: `v_1` + user mô phỏng drift) |
| `make aws-publish-model V=<n>` | Sao registry version n sang S3 kèm manifest |
| `make aws-promote [ARGS=--champion-only\|--auto-approve]` | Đọc `@champion` / `@challenger`, phát hành lên S3 nếu thiếu, chọn hoặc đóng Lambda version, ghi `models.auto.tfvars.json`, apply ([`deployment.md`](release/deployment.md)) |
| `make aws-deploy` | `terraform apply` stack `app` theo tfvars hiện có |
| `make aws-url` | In URL của HTTP API |
| `make aws-smoke` | Gọi health, dự đoán, user không tồn tại, `start` sai định dạng, path lạ, job, kết quả lưu sẵn (user 83: 200, user lạ: 404); kiểm mã trả về |
| `make aws-call-challenger P=<path> [M=GET]` | Gọi Function URL của alias `challenger`, ký SigV4 bằng `curl --aws-sigv4` và credential của profile |
| `make aws-canary-check [N=100]` | `scripts/canary_check.py`: N request tuần tự qua HTTP API, thống kê và kiểm điều kiện chốt theo Lambda version |
| `make aws-canary-check-async [N=40]` | `scripts/canary_check.py --async`: N job tuần tự, thống kê và kiểm điều kiện chốt theo registry version ghi trên job |
| `make aws-job U=<user> [ARGS=...]` | `scripts/run_job.py`: gửi một job qua HTTP API, poll tới khi xong, in thời gian chờ / chạy, so với response sync |
| `make aws-dlq` | Số message đang hiện / đang xử lý của hàng đợi job và DLQ |
| `make aws-precompute [ARGS="--users N"]` | `scripts/precompute.py run`: gọi dispatcher, chờ tới khi mọi user của lần chạy có item (hoặc hàng đợi rỗng và không có item mới trong 30 giây), in thời gian và số item theo model version |
| `make aws-precompute-status` | `scripts/precompute.py status`: số item của bảng theo nguồn ghi, model version, bản dữ liệu, lần chạy; message của hàng đợi tính sẵn và DLQ |
| `make aws-load [ARGS=...]` | `measure_aws/load_test.py run`: chạy Locust cho từng tổ hợp sync / async × nhóm user × mức đồng thời, gửi dồn job nặng, đọc log Lambda; kết quả thô ở `measure_aws/results/` (không commit), biểu đồ ở `docs/infra/lambda/images/` |
| `make aws-pause` | Reserved concurrency của function API, worker, reader về 0 bằng `aws lambda put-function-concurrency` và tắt hai event source mapping (có hiệu lực ngay), ghi `paused = true` để lần apply sau không bật lại |
| `make aws-resume` | Ngược lại: `paused = false`, reserved concurrency của API về `api_reserved_concurrency`, của reader về `reader_reserved_concurrency`, worker bỏ reserved concurrency, bật hai event source mapping |
| `make aws-dashboard` | In link dashboard `geolife` trên console CloudWatch |
| `make aws-alarms` | Trạng thái các alarm `geolife-*` |
| `make aws-drift-baseline V=<n> START=... END=...` | Dựng baseline drift của registry version n từ log dự đoán trong [START, END), ghi một lần lên `monitoring/baseline/model_v=<n>/` |
| `make aws-drift [START=... END=...]` | Gọi function drift ngay (cửa sổ gần nhất, hoặc khoảng đã cho), in PSI theo model version; lần gọi này cũng phát metric `DriftPSI` |
| `make tf-init / tf-plan / tf-apply / tf-output S=<stack>` | Terraform cho một stack; `tf-init` truyền tên bucket state (trừ `bootstrap`) |

## 14. `app`: cảnh báo và dashboard

Nguồn: [`observability.tf`](../../../infra/app/observability.tf). Cách đọc và số đo: [`monitoring.md`](monitoring/monitoring.md).

| Tài nguyên | Giá trị | Ghi chú |
| --- | --- | --- |
| SNS `geolife-alerts` | Subscription email theo `alert_email` | Email phải bấm link xác nhận thì mới nhận được thông báo |
| Alarm `geolife-api-latency-p95` | `AWS/ApiGateway` `Latency` p95 > `alarm_latency_p95_ms` (10 000 ms), 3 trong 5 chu kỳ 60 giây | |
| Alarm `geolife-api-5xx-rate` | `100 × 5xx / Count` > `alarm_5xx_rate_pct` (1%), 2 trong 3 chu kỳ 60 giây; chỉ tính phút có từ 5 request | Metric math: alarm đọc 2 metric |
| Alarm `geolife-{api,worker,reader}-throttles` | `AWS/Lambda` `Throttles` > 0 trong 60 giây | |
| Alarm `geolife-{api,worker,reader,drift,dispatch}-errors` | `AWS/Lambda` `Errors` > 0 trong 60 giây | Lỗi theo contract (4xx, 503) không tính |
| Alarm `geolife-jobs-oldest-age` | `ApproximateAgeOfOldestMessage` > `alarm_job_age_s` (600 giây), 2 chu kỳ 60 giây | |
| Alarm `geolife-jobs-dlq`, `geolife-precompute-dlq` | DLQ `ApproximateNumberOfMessagesVisible` > 0 | |
| Mọi alarm | `alarm_actions` và `ok_actions` là SNS; `treat_missing_data = notBreaching` | Không có request thì không có datapoint, coi là bình thường |
| Dashboard `geolife` | 5 hàng: traffic và latency; lỗi, concurrency, hàng đợi; số điểm, abstain, confidence theo `ModelVersion`; drift và trạng thái alarm; kết quả lưu sẵn (số lần đọc theo `outcome`, `Duration` của reader, hàng đợi tính sẵn) | Metric của app dùng `SEARCH` theo dimension nên model version mới tự hiện |

Metric của app (namespace `Geolife`) không có tài nguyên Terraform: function ghi dòng log theo Embedded Metric Format, CloudWatch tự tạo metric ([`src/geolife_api/monitoring/prediction_log.py`](../../../src/geolife_api/monitoring/prediction_log.py)).

## 15. `app`: job drift

Nguồn: [`drift.tf`](../../../infra/app/drift.tf). Cách tính và số đo: [`drift.md`](monitoring/drift.md).

| Tài nguyên | Giá trị | Ghi chú |
| --- | --- | --- |
| Function `geolife-drift` | Cùng image với API, handler `geolife_api.monitoring.drift.handler`; `drift_memory` (512 MB), timeout 120 giây; log group 30 ngày | Biến môi trường: `DRIFT_LOG_GROUPS` (log group của api, worker), `DRIFT_BASELINE_URI`, `DRIFT_WINDOW_S`, `DRIFT_LAG_S` |
| Execution role `geolife-drift` | `logs:FilterLogEvents` trên hai log group; `s3:GetObject` trên `monitoring/baseline/*`; `s3:ListBucket` giới hạn prefix đó | ListBucket để version chưa có baseline nhận 404 thay vì 403 |
| Lần gọi bất đồng bộ | `maximum_retry_attempts = 0` | Lần chạy sau tính lại cửa sổ gần nhất |
| Schedule `geolife-drift` | `rate(drift_rate_minutes minutes)`, input `{}`; `ENABLED` theo `drift_enabled`; không thử lại | Role `geolife-drift-scheduler` chỉ có `lambda:InvokeFunction` trên function này |
| Alarm `geolife-drift-psi` | `Geolife` `DriftPSI` (không dimension) Maximum > `drift_psi_threshold` (0,2), 1 chu kỳ `drift_rate_minutes`; `notBreaching`; gửi SNS khi ALARM và OK | |
| Alarm `geolife-drift-errors` | `AWS/Lambda` `Errors` > 0 trong 60 giây | Cùng khối `errors` với api, worker |
| Baseline | `s3://<bucket>/monitoring/baseline/model_v=<n>/baseline.json` | Không do Terraform tạo; `make aws-drift-baseline` ghi một lần |

## 16. `app`: kết quả lưu sẵn

Nguồn: [`precompute.tf`](../../../infra/app/precompute.tf); thiết kế ở [`precompute.md`](precompute/precompute.md).

| Tài nguyên | Cấu hình | Vì sao |
| --- | --- | --- |
| DynamoDB `geolife-predictions` | `PAY_PER_REQUEST`, khoá `user_id` (N), TTL theo `expires_at` | Mỗi user một item; tính tiền theo lần đọc / ghi; item hết hạn tự xoá |
| SQS `geolife-precompute` | Visibility timeout `6 × worker_timeout` = 540 giây; giữ message 4 ngày; `redrive_policy` sang DLQ với `maxReceiveCount = job_max_receives` (3) | Message tính sẵn không có trạng thái để đánh dấu, nên không có lần nhận dư như hàng đợi job |
| SQS `geolife-precompute-dlq` | Giữ message 14 ngày | |
| Event source mapping | Hàng đợi `geolife-precompute` → alias `live` của worker; `batch_size = 1`; `ReportBatchItemFailures`; `maximum_concurrency = precompute_max_concurrency` (5); `enabled = !paused` | Cùng canary với job; trần riêng để lần chạy không chiếm worker của job |
| Function `geolife-precompute-dispatch` | Cùng image, handler `geolife_api.precompute.handlers.dispatch`; 256 MB, timeout 60 giây; không `publish`, không alias; log group 30 ngày | Không chứa model, mỗi lần gọi dùng cấu hình mới nhất |
| Execution role `geolife-precompute-dispatch` | `s3:GetObject` trên `data/serving/*/manifest.json`; `sqs:SendMessage` trên hàng đợi tính sẵn; ghi log | Chỉ đọc manifest, không đọc điểm |
| Function `geolife-reader` | Cùng image, handler `geolife_api.precompute.handlers.reader`; `reader_memory` (256 MB), timeout 5 giây; reserved concurrency `reader_reserved_concurrency` (20), 0 khi `paused`; `publish = true`; log group 30 ngày | Không nạp model; đổi biến môi trường thì Lambda đóng version mới |
| Alias `live` của reader | Version vừa đóng của reader | API Gateway gọi alias, không gọi `$LATEST` |
| Execution role `geolife-reader` | `dynamodb:GetItem` trên bảng kết quả; ghi log | Chỉ đọc |
| Integration + route | `AWS_PROXY` tới alias `live` của reader, payload `2.0`, timeout 10 000 ms; route `GET /v1/users/{userId}/prediction` | |
| Permission `apigw-invoke-reader` | `apigateway.amazonaws.com`, qualifier `live`, `source_arn = <execution_arn>/*` | |

**Biến môi trường:**

| Function | Biến | Giá trị |
| --- | --- | --- |
| Dispatcher | `POINTS_URI` | Như function API: manifest của bản dữ liệu này là nguồn của nhóm user |
| Dispatcher | `PRECOMPUTE_QUEUE_URL`, `PRECOMPUTE_USERS`, `PRECOMPUTE_SEED` | Hàng đợi tính sẵn; `precompute_users` (100); `precompute_seed` (42) |
| Reader | `PREDICTIONS_TABLE` | `geolife-predictions` |
| Reader | `SERVING_MODEL_VERSIONS` | `local.serving_model_versions`: `live.model_version`, thêm `challenger.model_version` khi alias `live` của function API hoặc worker đang chia traffic; hiện là `1,3` |
| Reader | `DATA_VERSION` | `v_<data_version>` (hiện `v_2`) |
