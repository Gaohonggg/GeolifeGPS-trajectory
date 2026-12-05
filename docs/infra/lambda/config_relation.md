# Cấu hình và quan hệ hạ tầng AWS

Nguồn: [`infra/`](../../../infra) (ba stack) và [`Makefile`](../../../Makefile). Giá trị dưới đây là giá trị code đang khai báo. Kiến trúc và luồng: [`overview.md`](overview.md); concept: [`knowledges.md`](knowledges.md).

## 1. Stack và state

```mermaid
flowchart TB
  b["bootstrap<br/>bucket tfstate (state ở local)"]
  f["foundation<br/>S3 artifacts · ECR · budget"]
  a["app<br/>function · alias · HTTP API · SQS · DynamoDB<br/>alarm · dashboard · job drift"]
  b -->|"giữ state của"| f & a
  f -->|"terraform_remote_state: bucket, ECR"| a
```

| Cấu hình chung | Giá trị |
| --- | --- |
| Terraform / provider | `>= 1.10` / `hashicorp/aws ~> 6.0` |
| Backend (trừ `bootstrap`) | S3, `use_lockfile = true` (khoá bằng file `.tflock`, không cần DynamoDB), `encrypt = true` |
| Region | `ap-southeast-1` |
| Default tags | `Project = geolife`, `Stack = <tên stack>` |
| Profile | `AWS_PROFILE = geolife-dev` (Makefile) |

## 2. `bootstrap` và `foundation`

| Tài nguyên | Cấu hình | Vì sao |
| --- | --- | --- |
| Bucket `geolife-<account_id>-tfstate` | Versioning, chặn public, SSE-S3, bản cũ xoá sau 90 ngày | Khôi phục state khi hỏng hay ghi nhầm |
| Bucket `geolife-<account_id>-artifacts` | Versioning, chặn public, SSE-S3, chỉ nhận TLS; bản cũ xoá sau 30 ngày; `models/` không có rule xoá bản hiện hành | Version đã phát hành luôn còn để rollback |
| ECR `geolife-api` | Tag `IMMUTABLE` (git SHA), scan on push, giữ 5 image có tag mới nhất | Lambda version ghim image theo digest: image bị xoá thì version đó không chạy được |
| Budget `geolife-monthly` | 20 USD, email ở 50% và 100% | Chỉ gửi email, không dừng tài nguyên |

```text
geolife-<account_id>-artifacts
├── data/preprocess/v_<n>/            output của preprocess
├── data/serving/v_<n>/               điểm theo user cho API + manifest.json
├── models/<model>/v=<n>/             bản phát hành bất biến: model/ + manifest.json (ghi sau cùng)
└── monitoring/baseline/model_v=<n>/  baseline drift
```

## 3. `app`: function

| Function | Handler | RAM / timeout | Concurrency | Version, alias |
| --- | --- | --- | --- | --- |
| `geolife-api` | `lambda_handlers.api` | 2 048 MB / 29 s | Reserved 30 | `publish`; `live` (có trọng số), `challenger` + Function URL |
| `geolife-worker` | `lambda_handlers.worker` | 2 048 MB / 90 s | Event source mapping: 10 (job), 5 (tính sẵn) | `publish`; `live` (có trọng số) |
| `geolife-reader` | `precompute.handlers.reader` | 256 MB / 29 s | Reserved 20 | `publish`; `live` |
| `geolife-precompute-dispatch` | `precompute.handlers.dispatch` | 256 MB / 60 s | | Không version |
| `geolife-drift` | `monitoring.drift.handler` | 512 MB / 120 s | | Không version |

Chung cho mọi function: container image arm64 từ ECR, ghim theo digest; `entry_point = python -m awslambdaric`, `command` là handler; ngoài VPC; log JSON vào log group tạo trước bằng Terraform (30 ngày). `paused = true` đặt reserved concurrency về 0 và tắt event source mapping.

| Lựa chọn | Lý do |
| --- | --- |
| arm64 | Graviton rẻ hơn x86 cùng RAM |
| Timeout API 29 s | Dưới 30 s của API Gateway, để request quá hạn được ghi lỗi ở Lambda |
| Timeout reader = timeout API | Reader chờ function API khi bảng trượt |
| `publish = true` | Mỗi lần cấu hình đổi, Lambda đóng một version bất biến |

**Biến môi trường:**

| Function | Biến | Giá trị |
| --- | --- | --- |
| API, worker | `MODEL_URI` | `s3://<bucket>/models/geolife_home_office/v=<latest_model_version>/model` |
| API, worker, dispatcher | `POINTS_URI` | `s3://<bucket>/data/serving/v_<data_version>` (`v_2`) |
| API, worker | `JOBS_TABLE`, `JOBS_QUEUE_URL` | `geolife-jobs`, URL hàng đợi job |
| API, worker | `PREDICTIONS_TABLE`, `PREDICTIONS_TTL_DAYS` | `geolife-predictions`, 7 |
| API | `JOB_TTL_DAYS` | 7 |
| Worker | `JOB_MAX_RECEIVES`, `JOB_RETRY_DELAY_S`, `JOB_STALE_S`, `PRECOMPUTE_QUEUE_URL` | 3, 30, 120, URL hàng đợi tính sẵn |
| Reader | `PREDICTIONS_TABLE`, `DATA_VERSION` | `geolife-predictions`, `v_2` |
| Reader | `SERVING_MODEL_VERSIONS` | Model của `live`, thêm model của `challenger` khi đang chia traffic (hiện `1,3`) |
| Reader | `API_FUNCTION`, `COMPUTE_TIMEOUT_S` | ARN alias `live` của `geolife-api`; `api_timeout − 2` = 27 |
| Dispatcher | `PRECOMPUTE_QUEUE_URL`, `PRECOMPUTE_USERS`, `PRECOMPUTE_SEED` | URL hàng đợi, 100, 42 |
| Drift | `DRIFT_LOG_GROUPS`, `DRIFT_BASELINE_URI`, `DRIFT_WINDOW_S`, `DRIFT_LAG_S` | Log group của API, worker; prefix baseline; 300; 60 |
| Image | `HOME`, `NUMBA_CACHE_DIR` | `/tmp`, `/tmp/numba` (chỉ `/tmp` ghi được) |

## 4. `app`: ai gọi ai, bằng quyền gì

```mermaid
flowchart LR
  client(["Client"]) -->|"HTTPS, throttling 30/s"| apigw{{"HTTP API"}}
  apigw -->|"apigw-invoke-live"| fn["geolife-api:live"]
  apigw -->|"apigw-invoke-reader"| rd["geolife-reader:live"]
  rd -->|"role geolife-reader<br/>GetItem"| preds[("geolife-predictions")]
  rd -->|"role geolife-reader<br/>lambda:InvokeFunction"| fn
  dev(["Máy dev"]) -->|"SigV4, lambda:InvokeFunctionUrl"| chal["geolife-api:challenger"]
  fn & chal -->|"role geolife-api<br/>GetObject · ListBucket"| s3[("S3 data/serving · models")]
  fn -->|"role geolife-api<br/>PutItem · GetItem · UpdateItem · SendMessage"| jobs[("geolife-jobs · SQS jobs")]
  fn -->|"role geolife-api<br/>PutItem"| preds
  jobs -->|"event source mapping<br/>(quyền SQS của role geolife-worker)"| wk["geolife-worker:live"]
  wk -->|"role geolife-worker<br/>GetItem · UpdateItem · PutItem · GetObject"| jobs & preds & s3
  dev -->|"lambda:InvokeFunction"| disp["geolife-precompute-dispatch"]
  disp -->|"GetObject manifest · SendMessage"| pq[["SQS precompute"]] --> wk
  sched{{"Scheduler"}} -->|"role geolife-drift-scheduler"| drift["geolife-drift"]
  drift -->|"FilterLogEvents · GetObject baseline"| logs[("CloudWatch Logs")] & s3
```

| Quy tắc | Vì sao |
| --- | --- |
| Execution role chỉ có quyền đọc S3, không ghi | Function không sửa được model hay dữ liệu |
| `s3:ListBucket` có điều kiện `s3:prefix` | Để S3 trả `404` thay cho `403` với object không tồn tại ([`knowledges.md`](knowledges.md) mục 3) |
| Permission API Gateway gắn theo qualifier `live` | Integration gọi ARN của alias; permission không qualifier không áp dụng |
| Reader chỉ gọi được alias `live` của function API | Lần tính khi trượt đi qua canary như sync |
| Function URL dùng `AWS_IAM`, không có statement cho người ngoài | Chỉ identity trong tài khoản gọi được version của challenger |
| Không có access key trong image hay biến môi trường | Function dùng credential tạm của execution role |

## 5. `app`: HTTP API, hàng đợi, bảng

| Tài nguyên | Cấu hình |
| --- | --- |
| HTTP API `geolife-api` | Stage `$default`, `auto_deploy`; throttling 30 request/giây, burst 60 |
| Route `$default` | `AWS_PROXY` tới `geolife-api:live`, payload 2.0, timeout 30 000 ms: path lạ nhận `404` đúng contract của app |
| Route `GET /v1/users/{userId}/prediction` | `AWS_PROXY` tới `geolife-reader:live`, timeout 30 000 ms; ưu tiên hơn `$default` |
| Access log | `/aws/apigateway/geolife-api`, 14 ngày: `status`, `latencyMs`, `integrationMs`, `integrationError`, `lambdaRequestId` (nối sang log của function) |
| SQS `geolife-jobs` | Visibility 540 s (`6 × worker_timeout`), giữ 4 ngày, DLQ khi `maxReceiveCount = 4` |
| SQS `geolife-precompute` | Như trên, `maxReceiveCount = 3` |
| DLQ | Giữ 14 ngày |
| Event source mapping | `batch_size = 1`, `ReportBatchItemFailures`, `maximum_concurrency` 10 (job) / 5 (tính sẵn), gọi alias `live` của worker |
| DynamoDB `geolife-jobs` | On-demand, khoá `job_id` (S), TTL `expires_at` |
| DynamoDB `geolife-predictions` | On-demand, khoá `user_id` (N), TTL `expires_at` |
| SNS, alarm, dashboard | [`monitoring.md`](monitoring/monitoring.md) mục 4 |
| Schedule `geolife-drift` | `rate(1 minute)`, không thử lại; tắt bằng `drift_enabled = false` |

## 6. Biến và tfvars của `app`

| Biến | Mặc định | Đặt ở / ai sửa |
| --- | --- | --- |
| `latest_model_version`, `live`, `challenger` | | `models.auto.tfvars.json`, do `make aws-promote` ghi |
| `canary_weight` | 20, trong `[0, 100)` | `canary.auto.tfvars`, sửa tay rồi `make aws-deploy` |
| `paused` | `false` | `pause.auto.tfvars` (không commit), `make aws-pause` / `aws-resume` |
| `data_version` | 2 | |
| `api_memory`, `api_timeout`, `api_reserved_concurrency` | 2 048, 29, 30 | |
| `worker_memory`, `worker_timeout`, `worker_max_concurrency` | 2 048, 90, 10 | |
| `job_max_receives`, `job_retry_delay_s`, `job_ttl_days` | 3, 30, 7 | |
| `throttle_rate`, `throttle_burst` | 30, 60 | |
| `predictions_ttl_days`, `precompute_users`, `precompute_seed`, `precompute_max_concurrency` | 7, 100, 42, 5 | |
| `reader_memory`, `reader_reserved_concurrency` | 256, 20 | |
| `alarm_latency_p95_ms`, `alarm_5xx_rate_pct`, `alarm_job_age_s` | 10 000, 1, 600 | |
| `drift_rate_minutes`, `drift_window_minutes`, `drift_lag_s`, `drift_psi_threshold` | 1, 5, 60, 0,2 | |
| `alert_email` | `null` | `terraform.tfvars` (không commit) |

```json
{
  "latest_model_version": 1,
  "live":       { "lambda_version": 25, "worker_version": 6, "model_version": 1 },
  "challenger": { "lambda_version": 24, "worker_version": 5, "model_version": 3 }
}
```

`lambda_version` là version của `geolife-api`, `worker_version` của `geolife-worker`. `latest_model_version` là model của `$LATEST`, tức model mà version đóng tiếp theo sẽ chứa; nó không quyết định traffic. `canary_weight = 100` bị từ chối: chuyển hết traffic là chốt canary trên registry.

Output chính của stack: `url` (HTTP API), `challenger_url`, `live` / `challenger` (version, model, trọng số đang áp dụng), tên function, URL hàng đợi, UUID của event source mapping (cho `aws-pause`), `serving_model_versions`.
