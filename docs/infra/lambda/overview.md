# Hạ tầng AWS Lambda: tổng quan

API dự đoán home / office ([`openapi.yaml`](../../openapi.yaml)) chạy trên AWS Lambda sau API Gateway. Mỗi lần tính đọc điểm GPS của một user từ S3 và chạy một model version đã phát hành từ registry. Có ba cách lấy kết quả: sync (tính trong request), job async (hàng đợi → worker), và kết quả lưu sẵn (đọc theo khoá, trượt thì tính).

| Trang | Nội dung |
| --- | --- |
| **overview.md** | Kiến trúc, các luồng, quyết định chính, chi phí, lệnh |
| [`config_relation.md`](config_relation.md) | Cấu hình của từng stack Terraform, quyền, biến |
| [`knowledges.md`](knowledges.md) | Kiến thức nền: parquet trên S3, Lambda, HTTP API, canary, cold start |
| [`serving/request_flow.md`](serving/request_flow.md) | Một request đi qua API Gateway, Lambda, FastAPI |
| [`serving/serving_data.md`](serving/serving_data.md) | Dữ liệu điểm: mỗi user một file parquet trên S3 |
| [`serving/sizing.md`](serving/sizing.md) | Chọn RAM và hạn của pha init |
| [`release/deployment.md`](release/deployment.md) | Lambda version, alias, `make aws-promote` |
| [`release/deploy_strategies.md`](release/deploy_strategies.md) | Blue-green, canary, shadow; canary trên alias |
| [`async/async_jobs.md`](async/async_jobs.md) | Job async: SQS, worker, DynamoDB, thử lại, DLQ |
| [`async/sync_vs_async.md`](async/sync_vs_async.md) | Sync hay async: dùng khi nào |
| [`precompute/precompute.md`](precompute/precompute.md) | Kết quả lưu sẵn: tính trước, đọc theo khoá, tính khi trượt |
| [`monitoring/monitoring.md`](monitoring/monitoring.md) | Log dự đoán, metric, dashboard, alarm |
| [`monitoring/drift.md`](monitoring/drift.md) | Phát hiện drift bằng PSI |

Phương án trước đó (ECS Fargate + RDS): [`../fargate/`](../fargate/overview.md), nhánh `fargate`.

## 1. Kiến trúc

```mermaid
flowchart LR
  client(["Client"]) -->|"HTTPS"| apigw{{"API Gateway HTTP API<br/>throttling 30/s"}}
  devsig(["Máy dev, SigV4"]) -->|"Function URL"| chal

  subgraph fn["geolife-api (2 048 MB)"]
    live["alias live"]
    chal["alias challenger"]
    vA["version @champion"]
    vB["version @challenger"]
    live -->|"100 − w %"| vA
    live -->|"w % (canary)"| vB
    chal --> vB
  end

  apigw -->|"$default"| live
  apigw -->|"GET /v1/users/{id}/prediction"| reader["geolife-reader:live<br/>256 MB, không model"]
  reader -->|"GetItem"| preds[("DynamoDB<br/>geolife-predictions")]
  reader -->|"trượt: Invoke"| live
  fn -->|"PutItem"| preds

  fn -->|"job: PutItem · SendMessage"| jobs[("DynamoDB geolife-jobs")]
  fn --> sqs[["SQS geolife-jobs"]]
  sqs -->|"tối đa 10"| worker["geolife-worker:live<br/>chia canary như API"]
  sqs -.->|"quá 3 lần"| dlq[["DLQ"]]
  worker --> jobs

  disp["geolife-precompute-dispatch"] --> psqs[["SQS geolife-precompute"]]
  psqs -->|"tối đa 5"| worker
  worker -->|"PutItem"| preds

  s3[("S3<br/>model · điểm parquet · baseline")] -.-> fn & worker
  ecr[("ECR")] -.->|"image theo digest"| fn

  fn & worker & reader --> cw[("CloudWatch<br/>log · EMF")]
  sched{{"Scheduler mỗi phút"}} --> drift["geolife-drift"]
  cw --> drift --> alarm{{"Alarm → SNS → email"}}
```

Không có VPC, load balancer, database hay thành phần tính tiền theo giờ. Khi không có request, hệ thống tốn lưu trữ, metric riêng, dashboard, long polling rỗng của hai hàng đợi và job drift.

| Thành phần | Vai trò |
| --- | --- |
| **API Gateway HTTP API** | URL công khai, throttling, access log; `$default` tới alias `live` của `geolife-api`, `GET /v1/users/{userId}/prediction` tới reader |
| **`geolife-api`** | App FastAPI trong container image arm64; endpoint sync, nhận job, đọc job; tính khi reader gọi. Reserved concurrency 30 |
| **`geolife-worker`** | Cùng image: chạy job và message tính sẵn từ hai hàng đợi |
| **`geolife-reader`** | Đọc kết quả lưu sẵn, trượt thì gọi `geolife-api:live` |
| **`geolife-precompute-dispatch`** | Chọn nhóm user từ manifest, gửi mỗi user một message |
| **`geolife-drift`** | Mỗi phút so log dự đoán với baseline (PSI) |
| **Lambda version + alias** | Version là bản chụp bất biến (một image + một registry version); `live` chia traffic giữa `@champion` và `@challenger` |
| **S3 `models/…/v=<n>/`** | Bản sao bất biến của registry version n; function nạp model từ đây, không gọi Databricks |
| **S3 `data/serving/v_<n>/`** | Điểm GPS, mỗi user một file parquet; API đọc `v_2` |
| **DynamoDB** | `geolife-jobs` (trạng thái job), `geolife-predictions` (kết quả lưu sẵn); on-demand, TTL 7 ngày |
| **CloudWatch** | Log JSON, metric `Geolife` (EMF), alarm gửi SNS, dashboard `geolife` |

Ba stack Terraform: `bootstrap` (bucket state) → `foundation` (S3 artifacts, ECR, budget) → `app` (mọi thứ còn lại, luôn bật vì không tính tiền khi rảnh).

## 2. Các luồng

**Sync** ([`request_flow.md`](serving/request_flow.md)):

```mermaid
flowchart LR
  c(["Client"]) --> g{{"API Gateway"}} --> a["alias live<br/>chọn version theo trọng số"]
  a --> e["environment rảnh<br/>(không có: pha init nạp model)"]
  e --> f["FastAPI"] --> s[("S3: parquet của user")]
  f --> m["model"] --> r(["JSON"])
```

**Job async** ([`async_jobs.md`](async/async_jobs.md)):

```mermaid
flowchart LR
  c(["Client"]) -->|"POST /prediction-jobs"| a["geolife-api"] -->|"queued"| d[("geolife-jobs")]
  a --> q[["SQS"]] --> w["geolife-worker:live"] -->|"running → succeeded / failed"| d
  c -->|"GET /v1/jobs/{id}"| a
```

**Kết quả lưu sẵn** ([`precompute.md`](precompute/precompute.md)):

```mermaid
flowchart LR
  c(["Client"]) -->|"GET /prediction"| r["geolife-reader"] -->|"GetItem"| t[("geolife-predictions")]
  r -->|"trúng"| ok(["200, stored.hit = true"])
  r -->|"trượt"| a["geolife-api:live"] -->|"read_miss"| t
  a --> ok2(["200, stored.hit = false"])
  p["make aws-precompute"] --> q[["SQS"]] --> w["geolife-worker"] -->|"precompute"| t
```

**Phát hành** ([`deployment.md`](release/deployment.md)): code mới là commit → `make aws-push` → `make aws-promote`; model mới là gắn alias trên registry → `make aws-promote`. Canary: alias `live` chia `canary_weight` % sang version của `@challenger`, chốt hoặc huỷ trên registry rồi promote lại ([`deploy_strategies.md`](release/deploy_strategies.md)).

**Tạm dừng:** `make aws-pause` đặt reserved concurrency của API, worker, reader về 0 và tắt hai event source mapping; `make aws-resume` bật lại.

## 3. Quyết định chính

| Quyết định | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Compute | Lambda, container image arm64, ngoài VPC | ECS Fargate | Không tính tiền khi rảnh; mỗi environment một request nên request nặng không tranh RAM. Image vì thư viện vượt 250 MB của gói zip |
| Dữ liệu điểm | Mỗi user một file parquet trên S3 | RDS Postgres | Không cần VPC. User lớn nhất nhanh hơn khoảng 3 lần (61 MB parquet thay cho 173 MB CSV từ RDS) |
| Cổng HTTP | API Gateway HTTP API | Function URL, ALB | Throttling, access log, trỏ được vào alias; không tính theo giờ. Giới hạn 30 s, xa request nặng nhất (~4,5 s) |
| Chạy FastAPI | Mangum + `awslambdaric` | Lambda Web Adapter | Cùng app ở local và trên Lambda; handler Python tường minh |
| RAM | 2 048 MB | 1 769 / 3 008 MB | Request lớn nhất dùng 1,5 GB; 3 008 MB không nhanh hơn ([`sizing.md`](serving/sizing.md)) |
| Pha init | Nạp model ở thread nền, init dừng chờ ở 8,5 s | Nạp tuần tự | Import + nạp model mất 7–12 s, sát trần 10 s; quá trần thì Lambda chạy init lại trong request |
| Deploy model | Lambda version bất biến + alias có trọng số | CodeDeploy | Rollback là trỏ alias về version cũ; dừng quan sát bao lâu tuỳ ý |
| Async | SQS + worker Lambda + DynamoDB | Lambda async invoke, Step Functions | Thấy độ sâu hàng đợi, số lần thử, DLQ; ghi có điều kiện chặn xử lý trùng |
| Kết quả lưu sẵn | DynamoDB + reader riêng; trượt thì reader gọi function API | Redis; endpoint trong function API; client tự fallback | Đọc theo khoá vài ms, không VPC; lần đọc trúng không chờ nạp model; client gọi một lần và luôn có kết quả |
| Drift | PSI mỗi phút trên log dự đoán, baseline theo model version | KS test | Một số cho mọi loại trường; baseline chỉ là số đếm theo bin |

## 4. Chi phí

Đơn giá ở `ap-southeast-1`, chưa trừ hạn mức miễn phí.

| Thành phần | Đơn giá | Ví dụ |
| --- | --- | --- |
| Lambda arm64 | ~0,0000134 USD/GB-giây + 0,2 USD/triệu request | User trung vị (2 GB × 0,3 s) ≈ 0,000008 USD; user lớn nhất (2 GB × 4,5 s) ≈ 0,00012 USD |
| API Gateway HTTP API | ~1,25 USD/triệu request | |
| SQS, DynamoDB on-demand | 0,40 USD/triệu request SQS; 0,71 USD/triệu WRU, 0,14 USD/triệu RRU | Long polling rỗng khi rảnh: ~0,26 USD/tháng mỗi hàng đợi |
| Monitoring | 0,30 USD/metric, 0,10 USD/metric của alarm, 3 USD/dashboard mỗi tháng | Tối đa ~13 USD/tháng; job drift ~1,2 USD/tháng |
| Kết quả lưu sẵn | | Lần chạy 100 user ≈ 0,004 USD; 1 triệu lần đọc trúng ≈ 1,6 USD (trượt ≈ 11,1 USD, sync ≈ 9,7 USD) |
| S3, ECR | ~0,025 / ~0,1 USD/GB/tháng | Dữ liệu điểm ~2,2 GB, model, vài image |

**Trần khi URL bị gọi liên tục:** 30 environment API × 2 GB ≈ 2,9 USD/giờ, cộng 10 worker ≈ 1 USD/giờ. Budget 20 USD/tháng gửi email ở 50% và 100%. Log group tạo trước bằng Terraform để có retention (Lambda tự tạo thì giữ log vĩnh viễn).

## 5. Lệnh

| Khi nào | Lệnh |
| --- | --- |
| Một lần | `make tf-init S=<stack>`, `make tf-apply S=<stack>` cho `bootstrap`, `foundation`; `make aws-export-points`, `make aws-export-drift-points`; `make tf-init S=app` |
| Đầu phiên | `aws login --profile geolife-dev` |
| Code mới | Commit → `make aws-push` → `make aws-promote` |
| Model mới, đổi alias trên registry | `make aws-promote` |
| Đổi RAM, timeout, biến môi trường | Sửa `variables.tf` → `make aws-promote` |
| Đổi `canary_weight`, throttling, reserved concurrency | Sửa tfvars / biến → `make aws-deploy` |
| Kiểm tra | `make aws-smoke`; `make aws-canary-check` |
| Tính sẵn sau khi đổi model hoặc bản dữ liệu | `make aws-precompute`; `make aws-precompute-status` |
| Chặn mọi request / bật lại | `make aws-pause` / `make aws-resume` |
| Baseline drift cho model mới | `make aws-drift-baseline V=<n> START=... END=...` |
