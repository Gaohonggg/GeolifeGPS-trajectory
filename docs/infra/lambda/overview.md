# Hạ tầng AWS Lambda: tổng quan

API dự đoán home / office (`docs/openapi.yaml`) chạy trên AWS Lambda sau API Gateway. Mỗi request đọc điểm GPS của một user từ S3 và chạy một model version đã phát hành từ registry. Ngoài endpoint sync, API nhận job bất đồng bộ: job đi qua hàng đợi SQS tới một function worker, trạng thái và kết quả lưu trong DynamoDB. Server còn tính trước kết quả cho một nhóm user và lưu theo user: khi mở app, client đọc kết quả đó mà không chạy model, không có thì gọi sync. Trang này vẽ các thành phần, nói mỗi thành phần làm gì và các luồng chính; chi tiết nằm ở các trang khác trong thư mục này.

| Thư mục / trang | Nội dung |
| --- | --- |
| **overview.md** (trang này) | Kiến trúc, thành phần, các quyết định chính, chi phí, lệnh theo vòng đời |
| [`config_relation.md`](config_relation.md) | Giá trị cấu hình của từng stack Terraform: tài nguyên, biến, quyền, output, lệnh `make` |
| [`knowledges.md`](knowledges.md) | Kiến thức nền: parquet trên S3, execution environment, version / alias, HTTP API, canary, cold start |
| `serving/` | Phục vụ một request |
| [`request_flow.md`](serving/request_flow.md) | Một request đi qua API Gateway, Lambda, handler, FastAPI: từng khâu nhận gì, trả gì |
| [`serving_data.md`](serving/serving_data.md) | Dữ liệu điểm cho API: mỗi user một file parquet trên S3, cách dựng, cách đọc |
| [`sizing.md`](serving/sizing.md) | Số đo RAM, pha init, thời gian request dùng để chọn cỡ function |
| `release/` | Phát hành code và model |
| [`deployment.md`](release/deployment.md) | Lambda version, alias, `make aws-promote` |
| [`deploy_strategies.md`](release/deploy_strategies.md) | Blue-green, canary, shadow; runbook canary trên Lambda alias và kết quả đo |
| `async/` | Sync và async |
| [`async_jobs.md`](async/async_jobs.md) | Job bất đồng bộ: SQS, worker, DynamoDB; trạng thái job, thử lại, DLQ, chống xử lý trùng |
| [`sync_vs_async.md`](async/sync_vs_async.md) | Load test hai cách gọi: latency, throughput, lỗi, cold start, độ sâu hàng đợi; dùng cách nào khi nào |
| `precompute/` | Kết quả lưu sẵn |
| [`precompute.md`](precompute/precompute.md) | Lần chạy tính sẵn, bảng kết quả, function đọc, fallback sync, canary, lỗi; số đo và chi phí trên AWS |
| `monitoring/` | Theo dõi khi chạy |
| [`monitoring.md`](monitoring/monitoring.md) | Log dự đoán, metric của app (EMF), dashboard, alarm; độ trễ của log / metric, thời gian phát hiện sự cố, chi phí |
| [`drift.md`](monitoring/drift.md) | Phát hiện drift: PSI so với baseline theo model version, job theo lịch, alarm; mô phỏng drift trên dữ liệu tĩnh |

Hình của mọi trang nằm chung ở `images/`; notebook và script trong `measure_aws/` ghi hình vào đó.

Phương án trước đó (ECS Fargate + RDS) ở [`../fargate/`](../fargate/overview.md), code ở nhánh `fargate`.

## 1. Kiến trúc

```mermaid
flowchart LR
  subgraph dev["Máy dev"]
    nb["notebook tuning<br/>geolife.register"]
    exp["make aws-export-drift-points"]
    push["make aws-push"]
    promote["make aws-promote"]
    tf["Terraform"]
  end

  reg["MLflow registry (Databricks)<br/>@champion · @challenger"]
  ecr[("ECR<br/>geolife-api:&lt;git-sha&gt;")]
  s3[("S3 artifacts<br/>models/…/v=&lt;n&gt;/<br/>data/serving/v_2/<br/>monitoring/baseline/")]

  nb --> reg
  reg -->|"phát hành bản sao bất biến"| s3
  exp -->|"mỗi user một file parquet"| s3
  push --> ecr
  promote -->|"đọc alias"| reg
  promote --> tf

  client(["Client"]) -->|"HTTPS"| apigw{{"API Gateway<br/>HTTP API"}}
  devsig(["Máy dev, ký SigV4"]) -->|"Function URL"| chal

  subgraph fn["Lambda function geolife-api"]
    live["alias live"]
    chal["alias challenger"]
    v22["Lambda version 22<br/>registry v1 · stay_point v1"]
    v23["Lambda version 23<br/>registry v3 · dbscan v1"]
    live -->|"80%"| v22
    live -->|"20% (canary_weight)"| v23
    chal --> v23
  end

  apigw --> live
  ecr -.->|"image theo digest"| fn
  s3 -.->|"model: lúc init<br/>điểm của user: mỗi request"| fn
  fn --> cw[("CloudWatch Logs<br/>function · access log")]
  apigw --> cw

  fn -->|"job: PutItem / GetItem"| ddb[("DynamoDB<br/>geolife-jobs")]
  fn -->|"SendMessage"| sqs[["SQS geolife-jobs"]]
  sqs -->|"event source mapping<br/>tối đa 10 cùng lúc"| worker["Lambda function geolife-worker<br/>alias live, chia như API"]
  sqs -.->|"quá 3 lần nhận"| dlq[["SQS geolife-jobs-dlq"]]
  worker -->|"claim / kết quả"| ddb
  s3 -.-> worker
  worker --> cw

  devpre(["make aws-precompute"]) --> disp["Lambda function geolife-precompute-dispatch"]
  s3 -.->|"manifest"| disp
  disp -->|"mỗi user một message"| psqs[["SQS geolife-precompute"]]
  psqs -->|"event source mapping<br/>tối đa 5 cùng lúc"| worker
  worker -->|"PutItem"| preds[("DynamoDB<br/>geolife-predictions")]
  fn -->|"sync không start / end: PutItem"| preds
  apigw -->|"GET /v1/users/{userId}/prediction"| reader["Lambda function geolife-reader<br/>alias live, không nạp model"]
  reader -->|"GetItem"| preds

  sched{{"EventBridge Scheduler<br/>mỗi phút"}} --> drift["Lambda function geolife-drift"]
  cw -->|"log dự đoán 5 phút gần nhất"| drift
  s3 -.->|"baseline"| drift
  drift -->|"DriftPSI"| alarm{{"alarm → SNS → email"}}
```

Trạng thái trong sơ đồ là trạng thái đang deploy: alias `live` chạy registry v1 và chia 20% request sang registry v3 (canary), alias `challenger` trỏ vào registry v3.

## 2. Thành phần

| Thành phần | Làm gì | Tạo bởi |
| --- | --- | --- |
| **API Gateway HTTP API** | URL HTTPS công khai; throttling 30 request/giây (burst 60); access log; chuyển request tới alias `live` của function API dưới dạng event JSON (payload v2), riêng `GET /v1/users/{userId}/prediction` tới alias `live` của reader | Stack `app`, `api.tf`, `precompute.tf` |
| **Function `geolife-api`** | Chạy image của API (arm64, 2 048 MB, timeout 29 giây). Trần 30 request chạy cùng lúc (reserved concurrency) | Stack `app`, `function.tf` |
| **Function `geolife-worker`** | Cùng image, handler `worker`: chạy job từ hàng đợi (2 048 MB, timeout 90 giây, tối đa 10 job cùng lúc). Có Lambda version và alias `live` như function API: job chia theo `canary_weight` giữa model của `@champion` và `@challenger` | Stack `app`, `async.tf` |
| **SQS `geolife-jobs` + DLQ `geolife-jobs-dlq`** | Hàng đợi job; message nhận quá 3 lần chuyển vào DLQ (giữ 14 ngày) | Stack `app`, `async.tf` |
| **DynamoDB `geolife-jobs`** | Trạng thái và kết quả của job theo `job_id`; on-demand; TTL 7 ngày | Stack `app`, `async.tf` |
| **DynamoDB `geolife-predictions`** | Kết quả lưu sẵn, mỗi user một item: do worker ghi khi chạy tính sẵn và function API ghi khi request sync không có `start` / `end`; on-demand; TTL 7 ngày ([`precompute.md`](precompute/precompute.md)) | Stack `app`, `precompute.tf` |
| **Function `geolife-precompute-dispatch` + SQS `geolife-precompute` / DLQ** | Dispatcher lấy mẫu nhóm user từ manifest của bản dữ liệu, gửi mỗi user một message; event source mapping gọi alias `live` của worker (tối đa 5 cùng lúc), nên nhóm tính sẵn chia canary như job | Stack `app`, `precompute.tf` |
| **Function `geolife-reader`** | Phục vụ `GET /v1/users/{userId}/prediction` bằng một GetItem; 256 MB, không nạp model; chỉ trả kết quả của model và bản dữ liệu đang phục vụ, chưa hết hạn | Stack `app`, `precompute.tf` |
| **Lambda version** | Bản chụp bất biến của function: một image (theo digest) và một `MODEL_URI` (một registry version). Đánh số tăng dần, không sửa, không xoá | Lambda đóng mỗi khi cấu hình của function đổi (`publish = true`) |
| **Alias `live`** | Tên mà API Gateway gọi. Trỏ vào Lambda version của `@champion`; khi có `@challenger`, chia `canary_weight` % số lần gọi sang version của nó | Stack `app`; version do `make aws-promote` chọn |
| **Alias `challenger` + Function URL** | Trỏ vào Lambda version của `@challenger` (không có thì trùng `live`). Function URL dùng `AWS_IAM`: chỉ request ký SigV4 bằng credential trong tài khoản mới gọi được | Stack `app` |
| **Image `geolife-api`** | Python 3.12 slim + thư viện serve + `geolife_api`; `awslambdaric` nhận event, Mangum chuyển event thành request cho app FastAPI | `docker/api.Dockerfile`, `make aws-push` |
| **S3 `models/<model>/v=<n>/`** | Bản sao bất biến của registry version n (thư mục MLflow model, có code thuật toán) + `manifest.json`. Function nạp model từ đây, không gọi Databricks | `geolife.publish`, tự chạy trong `make aws-promote` |
| **S3 `data/serving/v_<n>/`** | Điểm GPS, mỗi user một file parquet sort theo thời gian + `manifest.json`. API đọc `v_2`: mọi file của `v_1` cộng hai bản biến đổi của mỗi user để thử drift | `make aws-export-points`, `make aws-export-drift-points` |
| **Registry trên Databricks** | Nơi đăng ký model version; alias `@champion` / `@challenger` quyết định version nào được deploy | Notebook tuning |
| **CloudWatch Logs** | `/aws/lambda/geolife-api`, `/aws/lambda/geolife-worker` (log JSON của function, 30 ngày; mỗi dự đoán một dòng `event = "prediction"`) và `/aws/apigateway/geolife-api` (access log, 14 ngày); metric của Lambda tách theo `ExecutedVersion` | Stack `app` |
| **Metric `Geolife`, alarm, SNS `geolife-alerts`, dashboard `geolife`** | Metric của app tách từ dòng log dự đoán (EMF) theo `Function` và `ModelVersion`; alarm (latency, 5xx, throttle, lỗi function, job chờ lâu, DLQ, drift) gửi email qua SNS; dashboard 4 hàng ([`monitoring.md`](monitoring/monitoring.md)) | Stack `app`, `observability.tf`; metric do function ghi |
| **Function `geolife-drift` + EventBridge Scheduler** | Mỗi phút so log dự đoán của 5 phút gần nhất với baseline của từng model version (PSI), phát metric `DriftPSI`; alarm `geolife-drift-psi` khi PSI > 0,2 ([`drift.md`](monitoring/drift.md)) | Stack `app`, `drift.tf` |
| **S3 `monitoring/baseline/model_v=<n>/`** | Baseline drift của registry version n; ghi một lần | `make aws-drift-baseline` |
| **Bucket state, ECR, budget** | Terraform state; kho image; email khi chi phí tháng vượt 50% / 100% của 20 USD | Stack `bootstrap`, `foundation` |

Không có VPC, load balancer, database hay thành phần nào tính tiền theo giờ. Khi không có request, hệ thống tốn tiền lưu trữ, metric riêng, dashboard, các lần long polling rỗng của hai hàng đợi và các lần chạy của job drift mỗi phút ([`drift.md`](monitoring/drift.md) D8).

## 3. Code nằm đâu, chạy ở đâu

| Thư mục / file | Vai trò | Chạy ở đâu |
| --- | --- | --- |
| `src/geolife_api/app/` | App FastAPI (`main`, `service`, `schemas`, `errors`, `config`), nạp model (`model`), nguồn điểm (`points.S3PointStore`) | Trong image trên Lambda |
| `src/geolife_api/jobs/` | Bảng và hàng đợi job (`store`), worker chạy job (`worker`) | Trong image |
| `src/geolife_api/precompute/` | Bảng kết quả lưu sẵn (`store`), message tính sẵn (`queue`), chọn nhóm user (`dispatch`), worker tính sẵn (`worker`), app đọc kết quả (`reader`), handler của dispatcher và reader (`handlers`) | Trong image |
| `src/geolife_api/monitoring/` | Dòng log dự đoán kèm metric EMF (`prediction_log`), job drift (`drift`) | Trong image |
| `src/geolife_api/lambda_handlers.py` | Handler của function `api` và `worker` (worker nhận message của hàng đợi job và hàng đợi tính sẵn) | Trong image |
| `src/geolife_ops/` | Dựng dữ liệu điểm `v_1` từ preprocess và `v_2` = `v_1` + user mô phỏng drift, upload lên S3 (`export_points`, `drift_scenarios`); dựng baseline drift (`drift_baseline`) | Máy dev; không nằm trong image, không đóng gói vào model |
| `src/geolife/` | Code thuật toán; `register` (đăng ký vào registry), `publish` (sao sang S3) | Máy dev. `register` đóng gói cả thư mục vào mỗi model version, nên code thuật toán lên Lambda bên trong thư mục MLflow model, không nằm trong image |
| `docker/api.Dockerfile` | Image của API | `make aws-build` / `aws-push` |
| `scripts/promote.py` | Đọc alias registry, phát hành lên S3, chọn Lambda version cho alias `live` / `challenger` | Máy dev |
| `scripts/canary_check.py` | Gửi request qua HTTP API, thống kê theo Lambda version, kiểm điều kiện chốt canary | Máy dev |
| `scripts/run_job.py` | Gửi một job, poll tới khi xong, in các mốc thời gian, so với response sync | Máy dev (`make aws-job`) |
| `scripts/precompute.py` | Gọi dispatcher và chờ lần chạy xong; đếm item của bảng kết quả | Máy dev (`make aws-precompute`, `aws-precompute-status`) |
| `measure_aws/` | Phép đo trên AWS: load test sync và async (`load_test.py`, `locustfile.py`, [`sync_vs_async.md`](async/sync_vs_async.md)); cold start và thời gian request (`measure_lambda_latency.py`, [`sizing.md`](serving/sizing.md)); notebook `monitoring.ipynb` ([`monitoring.md`](monitoring/monitoring.md)), `drift.ipynb` ([`drift.md`](monitoring/drift.md)), `precompute.ipynb` ([`precompute.md`](precompute/precompute.md)) | Máy dev |
| `infra/bootstrap`, `infra/foundation`, `infra/app` | Ba stack Terraform | Máy dev |
| `Makefile` | Lối vào của mọi lệnh: `make aws-*` / `make tf-*` cho AWS, `make test` cho test | Máy dev |

## 4. Các stack Terraform

```mermaid
flowchart TB
  b["bootstrap<br/>bucket tfstate"]
  f["foundation<br/>S3 artifacts · ECR · budget"]
  a["app<br/>function API · alias live / challenger<br/>Function URL · HTTP API · log group<br/>SQS · DynamoDB · function worker<br/>kết quả lưu sẵn · alarm · dashboard · job drift"]
  b -->|"giữ state của"| f & a
  f -->|"output: bucket, ECR"| a
```

| Stack | Tính phí | Vòng đời |
| --- | --- | --- |
| `bootstrap` | ~0 | Tạo một lần; state ở local |
| `foundation` | Lưu trữ S3 / ECR | Luôn bật |
| `app` | Theo request (Lambda, API Gateway, SQS, DynamoDB), theo dung lượng log, theo metric riêng và alarm; job drift chạy mỗi phút | Luôn bật; không phải dựng / huỷ mỗi phiên |

## 5. Các luồng chính

**Phục vụ một request** ([`request_flow.md`](serving/request_flow.md)):

```
Client ─► API Gateway (throttling) ─► alias live ─► chọn Lambda version theo trọng số
      ─► environment đang rảnh của version đó (không có thì dựng mới: pha init nạp model từ S3)
      ─► handler ─► FastAPI ─► đọc file parquet của user trên S3 ─► model ─► JSON
```

**Job bất đồng bộ** ([`async_jobs.md`](async/async_jobs.md)):

```
Client ─► POST /v1/users/{id}/prediction-jobs ─► alias live ─► DynamoDB (queued) + SQS ─► 202 + job_id
SQS ─► event source mapping ─► alias live của worker ─► chọn Lambda version theo trọng số ─► DynamoDB (succeeded / failed)
Client ─► GET /v1/jobs/{id} ─► alias live ─► DynamoDB
```

**Kết quả lưu sẵn** ([`precompute.md`](precompute/precompute.md)):

```
make aws-precompute ─► dispatcher ─► SQS geolife-precompute (mỗi user một message)
SQS ─► event source mapping ─► alias live của worker ─► chọn Lambda version theo trọng số ─► DynamoDB geolife-predictions
Client ─► GET /v1/users/{id}/prediction ─► alias live của reader ─► GetItem ─► 200 | 404 / 503 ─► client gọi POST sync
POST /v1/users/{id}/predictions (không start / end) ─► chạy model ─► PutItem vào geolife-predictions ─► 200
```

**Phát hành** ([`deployment.md`](release/deployment.md)):

```
code mới:  git commit ─► make aws-push ─► make aws-promote   (đóng Lambda version mới với image mới, cùng model)
model mới: gắn alias trên registry ─► make aws-promote        (phát hành lên S3 nếu thiếu, chọn / đóng Lambda version, dán alias)
```

**Canary** ([`deploy_strategies.md`](release/deploy_strategies.md)): gắn `@challenger` → `make aws-promote` → alias `live` chia `canary_weight` % sang version mới → `make aws-canary-check` → chốt (`@challenger` lên `@champion`) hoặc huỷ (xoá `@challenger`), rồi `make aws-promote`.

**Tạm dừng:** `make aws-pause` đặt reserved concurrency của function API, worker và reader về 0 và tắt hai event source mapping: mọi request nhận `503` ngay, job và message tính sẵn đã gửi nằm lại trên hàng đợi; `make aws-resume` bật lại.

## 6. Các quyết định chính

| Quyết định | Chọn | Thay cho | Lý do |
| --- | --- | --- | --- |
| Compute | Lambda, container image arm64, ngoài VPC | ECS Fargate | Không tính tiền khi không có request, không phải dựng / huỷ mỗi phiên; mỗi environment xử lý một request nên request nặng không tranh RAM của nhau. Image vì thư viện vượt 250 MB của gói zip |
| Dữ liệu điểm | Mỗi user một file parquet trên S3 | RDS Postgres | Lambda nối RDS phải vào VPC, kéo theo VPC endpoint hoặc NAT. User lớn nhất nhanh hơn khoảng 3 lần (61 MB parquet thay cho 173 MB CSV từ RDS, [`sizing.md`](serving/sizing.md) L7) |
| Cổng HTTP | API Gateway HTTP API | Function URL, ALB | Có throttling, access log, trỏ được vào alias; không tính theo giờ như ALB. Giới hạn 30 giây mỗi request, xa request nặng nhất (~4,5 giây) |
| Chạy FastAPI | Mangum + `awslambdaric` | Lambda Web Adapter, base image của AWS | Handler Python tường minh, cùng app FastAPI ở local và trên Lambda; image ở local và trên AWS giống nhau |
| Deploy model | Lambda version bất biến + alias, trọng số canary đặt bằng biến Terraform | CodeDeploy | Thấy rõ cơ chế, dừng quan sát bao lâu tuỳ ý, rollback là dán lại alias lên version cũ |
| RAM | 2 048 MB | 1 769 / 3 008 MB | Request lớn nhất dùng 1,5 GB; thêm RAM không làm request hay pha init nhanh hơn ([`sizing.md`](serving/sizing.md)) |
| Async | SQS + worker Lambda + DynamoDB | Lambda async invoke, Step Functions, job trên S3 | Thấy được hàng đợi, số lần thử, DLQ; ghi có điều kiện của DynamoDB chặn xử lý trùng; khi rảnh chỉ tốn các lần long polling rỗng của SQS ([`async_jobs.md`](async/async_jobs.md)) |
| Kết quả lưu sẵn | DynamoDB + function đọc riêng (không nạp model); tính sẵn qua hàng đợi riêng tới worker sẵn có | ElastiCache (Redis), endpoint đọc trong function API | Đọc theo khoá vài ms, không tính tiền khi rảnh, không cần VPC; lần đọc không chờ pha init nạp model và không chiếm concurrency của sync; tính sẵn đi cùng canary với job ([`precompute.md`](precompute/precompute.md)) |

## 7. Chi phí

Đơn giá ước tính ở Singapore, chưa trừ hạn mức miễn phí; kiểm lại bằng AWS Pricing Calculator.

| Thành phần | Đơn giá | Ví dụ |
| --- | --- | --- |
| Lambda arm64 | ~0,0000134 USD/GB-giây + 0,2 USD/triệu request; pha init cũng tính | Request của user trung vị (2 GB × ~0,3 giây) ≈ 0,000008 USD; của user lớn nhất (2 GB × ~4,5 giây) ≈ 0,00012 USD |
| API Gateway HTTP API | ~1–1,3 USD/triệu request | |
| SQS, DynamoDB on-demand | 0,40 USD/triệu request SQS; 0,71 USD/triệu WRU, 0,1425 USD/triệu RRU DynamoDB (item ≤ 1 KB: 1 WRU mỗi lần ghi; 0,5 RRU mỗi lần đọc eventually consistent, 1 RRU khi strongly consistent); lưu trữ 25 GB đầu miễn phí | Một job ≈ 3 request SQS (gửi, nhận, xoá) + 3 lần ghi, vài lần đọc DynamoDB. Long polling rỗng khi rảnh: 0,6–1 triệu request/tháng ([`async_jobs.md`](async/async_jobs.md) mục 6) |
| CloudWatch Logs | ~0,7 USD/GB ghi vào | |
| CloudWatch metric riêng, alarm, dashboard | 0,30 USD/metric/tháng; 0,10 USD/metric mà alarm đọc/tháng; 3 USD/dashboard/tháng | 30 metric riêng (10 tên × 3 tổ hợp `Function`, `ModelVersion`), 9 metric của alarm, 1 dashboard: tối đa khoảng 13 USD/tháng; dòng log dự đoán 1,18 GB mỗi 1 triệu dự đoán ([`monitoring.md`](monitoring/monitoring.md) M6) |
| Kết quả lưu sẵn | Theo lượng dùng; long polling của hàng đợi tính sẵn và 4 alarm cố định | Một lần chạy 100 user ≈ 0,004 USD; 1 triệu lần đọc ≈ 1,6 USD (sync: ≈ 9,8 USD); cố định ≈ 0,7 USD/tháng ([`precompute.md`](precompute/precompute.md) P4) |
| Job drift | Lambda mỗi phút (~0,25 giây × 512 MB); 3 metric `DriftPSI`; 2 alarm | Khoảng 1,2 USD/tháng, chủ yếu là metric ([`drift.md`](monitoring/drift.md) D8) |
| S3, ECR | ~0,025 USD/GB/tháng; ~0,1 USD/GB/tháng | Dữ liệu điểm ~2,2 GB (`v_1` 0,6 GB, `v_2` 1,6 GB), model, vài image |

**Trần chi phí khi URL bị gọi liên tục:** reserved concurrency 30 × 2 GB × 3 600 giây ≈ 2,9 USD/giờ cho function API, cộng 10 worker × 2 GB × 3 600 giây ≈ 1 USD/giờ khi job dồn liên tục (giá arm64 ~0,0000133 USD/GB-giây). Chi phí chỉ phát sinh khi có request: trần chỉ là mức tối đa. Budget 20 USD/tháng ở `foundation` gửi email ở 50% và 100%.

Bẫy chi phí đã chặn trong cấu hình:

- Log group do Lambda tự tạo giữ log vĩnh viễn: hai log group được tạo trước bằng Terraform với retention.
- URL của HTTP API là công khai (chưa có xác thực): throttling của stage, reserved concurrency và `make aws-pause` giới hạn thiệt hại. URL không ghi vào repo.

## 8. Lệnh theo vòng đời

| Khi nào | Lệnh |
| --- | --- |
| Một lần | `make tf-init S=<stack>` → `make tf-apply S=<stack>` cho `bootstrap`, `foundation`; `make tf-init S=app`; `make aws-export-points` |
| Đầu phiên | `aws login --profile geolife-dev` |
| Có code mới | Commit → `make aws-push` → `make aws-promote` |
| Có model mới / đổi alias trên registry | `make aws-promote` |
| Đổi RAM, timeout, biến môi trường | Sửa `variables.tf` → `make aws-promote` |
| Đổi tỉ lệ canary, throttling, reserved concurrency | Sửa tfvars / biến → `make aws-deploy` |
| Kiểm tra | `make aws-smoke`; `API_URL=$(make -s aws-url) uv run pytest -m integration`; `make aws-canary-check`; `make aws-job U=83`; `make aws-dlq`; `make aws-load` |
| Tính sẵn cho nhóm user (sau khi đổi model hoặc bản dữ liệu) | `make aws-promote` → `make aws-precompute`; xem bảng: `make aws-precompute-status` |
| Gọi thẳng version mới | `make aws-call-challenger P=/v1/users/5/predictions` |
| Chặn mọi request / bật lại | `make aws-pause` / `make aws-resume` |
| Model version mới cần baseline drift | Gửi traffic tham chiếu vào Lambda version của nó → `make aws-drift-baseline V=<n> START=... END=...` |
| Xem drift ngay | `make aws-drift` |
