<div align="center">

# GeoLife Home / Office

**Suy ra nơi ở (home) và nơi làm việc (office) của từng user từ quỹ đạo GPS thô, phục vụ qua API serverless trên AWS.**

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Mangum-009688?logo=fastapi&logoColor=white)
![MLflow](https://img.shields.io/badge/MLflow-Unity_Catalog-0194E2?logo=mlflow&logoColor=white)
![AWS Lambda](https://img.shields.io/badge/AWS_Lambda-arm64-FF9900?logo=awslambda&logoColor=white)
![Terraform](https://img.shields.io/badge/Terraform-3_stacks-844FBA?logo=terraform&logoColor=white)
![uv](https://img.shields.io/badge/uv-managed-DE5FE9?logo=uv&logoColor=white)

[Pipeline](#-pipeline) · [Kiến trúc AWS](#%EF%B8%8F-kiến-trúc-aws) · [Model](#-model) · [API](#-api) · [Phát hành](#-phát-hành) · [Tài liệu](#-tài-liệu) · [Chạy ở local](#-chạy-ở-local)

</div>

---

## ✨ Điểm chính

|  |  |
| --- | --- |
| 🧭 **Không có nhãn** | [GeoLife Trajectories 1.3](https://www.microsoft.com/en-us/research/publication/geolife-gps-trajectory-dataset-user-guide/) không có nhãn home / office; confidence đo **độ ổn định** (bootstrap theo tuần), không phải accuracy |
| 🧪 **4 model có version** | `stay_point` v1/v2, `dbscan` v1/v2; tham số chọn trên `dev`, báo cáo trên `holdout`, đăng ký lên MLflow registry |
| ⚡ **Serverless** | Lambda container arm64 sau HTTP API Gateway; không VPC, không thành phần tính tiền theo giờ |
| 🐤 **Canary trên alias** | `@champion` / `@challenger` trên registry → Lambda version bất biến → alias `live` chia `canary_weight` % |
| 📬 **Sync + async** | Endpoint sync, và job async qua SQS → worker → DynamoDB, có DLQ và chống xử lý trùng |
| 🗂️ **Kết quả lưu sẵn** | Server tính trước cho một nhóm user, app đọc bằng một GetItem; bảng trượt thì server tính ngay trong lần đọc và lưu lại |
| 📈 **Monitoring & drift** | Metric EMF theo model version, alarm → SNS, dashboard; job PSI mỗi phút so với baseline |

---

## 🔁 Pipeline

```mermaid
flowchart LR
  raw[(".plt thô<br/>182 user")] --> eda["EDA<br/>chỉ dữ liệu thô"]
  eda --> pre["Preprocess v_n<br/>làm sạch · dev / holdout"]
  pre --> tune["Tuning model v_k<br/>chọn tham số trên dev"]

  subgraph model["Một model version"]
    direction LR
    stay["stay"] --> place["place"] --> ho["home / office<br/>+ confidence"]
  end

  tune --> model
  model --> reg[("MLflow registry<br/>Databricks")]
  reg --> aws["AWS Lambda API"]

  classDef data fill:#e8f1fb,stroke:#3b82f6,color:#0b2545
  classDef step fill:#f3f4f6,stroke:#6b7280,color:#111827
  classDef out fill:#fff4e5,stroke:#f59e0b,color:#3b2600
  class raw,reg data
  class eda,pre,tune,stay,place,ho step
  class aws out
```

Preprocess và model đều có version riêng, mỗi version là một thư mục có `config.yaml`. Version đã có kết quả thì không sửa: đổi tham số thì tạo version mới.

---

## ☁️ Kiến trúc AWS

```mermaid
flowchart TB
  client(["Client"]) -->|HTTPS| apigw{{"API Gateway HTTP API<br/>throttling · access log"}}

  subgraph api["Lambda geolife-api · arm64 · FastAPI + Mangum"]
    direction LR
    live["alias live"] -->|"100 − w %"| champ["version @champion"]
    live -.->|"canary w %"| chal["version @challenger"]
  end
  apigw --> live

  subgraph store["Lưu trữ"]
    direction LR
    s3[("S3 artifacts<br/>model · điểm GPS parquet · baseline")]
    ecr[("ECR<br/>image theo git SHA")]
  end
  store -.->|"image · model lúc init · điểm mỗi request"| api

  subgraph async["Job bất đồng bộ"]
    direction LR
    sqs[["SQS geolife-jobs"]] --> worker["Lambda geolife-worker"]
    sqs -.->|"quá 3 lần nhận"| dlq[["DLQ"]]
    worker --> ddb[("DynamoDB geolife-jobs")]
  end
  api -->|"tạo / đọc job"| async

  subgraph pre["Kết quả lưu sẵn"]
    direction LR
    disp["Lambda dispatcher<br/>make aws-precompute"] --> pq[["SQS geolife-precompute"]] --> pworker["Lambda geolife-worker"]
    pworker --> preds[("DynamoDB geolife-predictions")]
    reader["Lambda geolife-reader"] -->|GetItem| preds
  end
  apigw -->|"GET /v1/users/{id}/prediction"| reader
  reader -->|"trượt: gọi alias live"| live
  api -->|"tính khi trượt, sync không start / end: ghi"| preds

  subgraph obs["Monitoring"]
    direction LR
    cw[("CloudWatch<br/>log · EMF · dashboard")] --> drift["Lambda geolife-drift<br/>PSI mỗi phút"] --> alarm{{"Alarm → SNS → email"}}
  end
  async --> obs
  api --> obs

  classDef aws fill:#fff4e5,stroke:#f59e0b,color:#3b2600
  classDef store fill:#e8f1fb,stroke:#3b82f6,color:#0b2545
  class apigw,live,champ,chal,worker,drift,alarm,disp,pworker,reader aws
  class s3,ecr,ddb,sqs,dlq,cw,pq,preds store
```

Không có VPC, load balancer hay database: khi không có request, hệ thống chỉ tốn lưu trữ, metric riêng và job drift. Sơ đồ đầy đủ (Function URL cho challenger, EventBridge Scheduler, Terraform), bảng thành phần, quyết định và chi phí: [**docs/infra/lambda/overview.md**](docs/infra/lambda/overview.md).

| Stack Terraform | Nội dung |
| --- | --- |
| `bootstrap` | bucket state |
| `foundation` | bucket artifacts, ECR, budget |
| `app` | function Lambda (alias `live` / `challenger`), Function URL, HTTP API, SQS + DynamoDB + worker, kết quả lưu sẵn (bảng, hàng đợi, dispatcher, reader), alarm, SNS, dashboard, job drift theo lịch |

> Phương án ECS Fargate + RDS (nhánh `fargate`, chỉ để đọc): [docs/infra/fargate/](docs/infra/fargate/overview.md).

---

## 🧪 Model

Kết quả trên `holdout` (47 user, 5,6 triệu điểm, `data_v1`):

| Registry | Model | Ý tưởng | Home dự đoán | Office dự đoán | Confidence home (p50) | Stay / ngày |
| :---: | --- | --- | :---: | :---: | :---: | :---: |
| 1 | `stay_point` v1 | stay point, neo cố định ở điểm đầu | 25 / 47 | 18 / 47 | 0,75 | 2,16 |
| 2 | `stay_point` v2 | neo động: tâm các điểm đã nhận | 25 / 47 | 19 / 47 | 0,85 | 2,08 |
| 3 | `dbscan` v1 | DBSCAN trên ô lưới, trọng số thời gian; toạ độ ô = tâm hình học | 33 / 47 | 23 / 47 | 0,93 | 1,28 |
| 4 | `dbscan` v2 | toạ độ ô = trung bình có trọng số thời gian của các điểm trong ô | 33 / 47 | 23 / 47 | 0,89 | 1,27 |

User còn lại là **abstain** kèm lý do (`insufficient_nights`, `no_night_stay`, `insufficient_workdays`, `no_distinct_office`). Cách đánh giá: [evaluation](docs/evaluation.md) · [confidence](docs/confidence.md). Số liệu thô: `results/data_v1/<model>/<split>/metrics.json`.

<details>
<summary><b>Tuning và registry</b></summary>

Mỗi `models_tuning/<tên>/v_<k>/` có `config.yaml` (tham số + `data_version`) và `tuning.ipynb`: chọn từng tham số trên `dev`, ô cuối eval trên `holdout` rồi đăng ký lên MLflow trên Databricks (version đã đăng ký thì bỏ qua). Kết quả ở `results/data_v<n>/<tên>_v<k>/<split>/` (`predictions.csv`, `metrics.json`).

```bash
uv run jupyter nbconvert --to notebook --execute --inplace models_tuning/stay_point/v_1/tuning.ipynb
```

Chỉ eval lại trên `holdout`:

```bash
uv run python -m geolife.run --model stay_point --version 1 --split holdout
```

Mọi thuật toán chung một registered model trong Unity Catalog (`MLFLOW_MODEL_NAME`, vd. `workspace.geolife.geolife_home_office`); version là thứ tự đăng ký, tag `algorithm` và `config_version` cho biết thuật toán và config. Một version chứa code thuật toán, `config.yaml` và signature input / output, nên image của API không chứa code `geolife`. Thêm thuật toán mới: thêm vào `REGISTRY` trong `src/geolife/models/__init__.py` và tạo `models_tuning/<tên>/v_<k>/`.

</details>

<details>
<summary><b>Dữ liệu và preprocess</b></summary>

- **EDA** (`EDA/01`–`05`): chỉ phân tích dữ liệu thô, đọc thẳng file `.plt`; không chạy giải thuật. Hình ở `EDA/figures/`.
- **Preprocess** (`preprocess/v_<n>/`): `config.yaml` + `preprocess.ipynb`, gọi hàm trong `src/geolife/preprocess.py`, in mẫu kiểm tra sau mỗi bước. Output ở `data/preprocess/v_<n>/`, chia `dev` / `holdout`.

```bash
uv run jupyter nbconvert --to notebook --execute --inplace preprocess/v_1/preprocess.ipynb
```

</details>

---

## 🔌 API

| Method | Đường dẫn | Việc làm |
| --- | --- | --- |
| `GET` | `/v1/health` | kiểm tra sống |
| `GET` | `/v1/users/{userId}/prediction` | kết quả trên toàn bộ điểm của user: đọc bảng lưu sẵn, trượt thì tính ngay và lưu lại (`stored.hit`) |
| `POST` | `/v1/users/{userId}/predictions` | chạy model trong request, trả home / office (`?start=&end=` tuỳ chọn); không có `start` / `end` thì ghi kết quả vào bảng lưu sẵn |
| `POST` | `/v1/users/{userId}/prediction-jobs` | nhận job, trả `202` + `job_id` |
| `GET` | `/v1/jobs/{jobId}` | trạng thái và kết quả job |

```jsonc
// POST /v1/users/5/predictions
{
  "user_id": 5,
  "n_points": 109040,
  "model": { "name": "stay_point", "version": 1 },
  "home":   { "lat": 40.0106879, "lon": 116.3219049, "days": 25, "confidence": 0.55, "regularity": 0.676 },
  "office": { "lat": 40.0002048, "lon": 116.3269257, "days": 18, "confidence": 0.55, "regularity": 0.667 }
}
```

Contract đầy đủ: [openapi.yaml](docs/openapi.yaml) · nguyên tắc thiết kế: [api_design](docs/api_design.md) · đường đi của một request: [request_flow](docs/infra/lambda/serving/request_flow.md).

---

## 🚀 Phát hành

```mermaid
flowchart LR
  A["1 · Dữ liệu điểm<br/>make aws-export-points"] --> B["2 · Image<br/>make aws-build<br/>make aws-push"]
  B --> C["3 · Promote<br/>make aws-promote"]
  C --> D["4 · Kiểm tra<br/>make aws-smoke<br/>make aws-canary-check"]
  D --> E{"canary ổn?"}
  E -->|"có: @challenger → @champion"| C
  E -->|"không: xoá @challenger"| C
```

| Bước | Lệnh | Việc làm |
| --- | --- | --- |
| 1. Dữ liệu điểm | `make aws-export-points` | dựng điểm theo user từ `data/preprocess/v_1/`, upload lên `s3://geolife-<account_id>-artifacts/data/serving/v_1/` ([serving_data](docs/infra/lambda/serving/serving_data.md)) |
| | `make aws-export-drift-points` | `data/serving/v_2/` = `v_1` + hai bản biến đổi của mỗi user để thử drift; API đang đọc bản này ([drift §6](docs/infra/lambda/monitoring/drift.md)) |
| 2. Image | `make aws-build` · `make aws-push` | build `docker/api.Dockerfile` cho `linux/arm64`, tag theo git SHA, đẩy lên ECR; từ chối khi còn thay đổi chưa commit |
| 3. Promote | `make aws-promote` | đọc `@champion` / `@challenger` trên registry, phát hành lên S3 version còn thiếu, đưa alias `live` lên Lambda version của `@champion` và chia `canary_weight` % (`infra/app/canary.auto.tfvars`) sang `@challenger` |
| 4. Kiểm tra | `make aws-smoke` · `make aws-canary-check` | gọi các endpoint; đo tỉ lệ, 5xx, latency theo Lambda version |
| Dừng khẩn | `make aws-pause` / `make aws-resume` | chặn mọi request và dừng worker / bật lại |

Quy trình đầy đủ: [deployment](docs/infra/lambda/release/deployment.md) · [deploy_strategies](docs/infra/lambda/release/deploy_strategies.md).

<details>
<summary><b>Vận hành và đo đạc</b></summary>

| Lệnh | Việc làm |
| --- | --- |
| `make aws-job U=83` | gửi một job async, poll tới khi xong, so với endpoint sync |
| `make aws-precompute` · `make aws-precompute-status` | chạy tính sẵn cho nhóm user và chờ xong; đếm kết quả lưu sẵn theo nguồn, model, lần chạy |
| `make aws-load` | load test sync và async (Locust) |
| `make aws-dashboard` · `make aws-alarms` · `make aws-dlq` | dashboard CloudWatch, trạng thái alarm, hàng đợi job và DLQ |
| `make aws-drift-baseline` · `make aws-drift` | dựng baseline drift, chạy job drift (PSI theo model version) |

Mọi số đo trong `docs/` lấy trên AWS bằng `measure_aws/` (`monitoring.ipynb`, `drift.ipynb`, `precompute.ipynb`, load test); kết quả thô ở `measure_aws/results/` (không commit).

</details>

---

## 📚 Tài liệu

| Giai đoạn | Code / notebook | Tài liệu |
| --- | --- | --- |
| Dữ liệu & EDA | `EDA/01`–`05` | [gps_data_preprocessing](docs/gps_data_preprocessing.md) · [eda_findings](docs/eda_findings.md) |
| Preprocess | `preprocess/v_1/` | [preprocess_v1](docs/preprocess_v1.md) |
| Đánh giá | `src/geolife/evaluation.py` | [evaluation](docs/evaluation.md) · [confidence](docs/confidence.md) |
| Model & tuning | `models_tuning/<tên>/v_<k>/` | [stay_point v1](docs/models/stay_point_v1.md) · [v2](docs/models/stay_point_v2.md) · [dbscan v1](docs/models/dbscan_v1.md) · [v2](docs/models/dbscan_v2.md) |
| API | `src/geolife_api/` | [api_design](docs/api_design.md) · [openapi.yaml](docs/openapi.yaml) |
| Hạ tầng AWS | `infra/`, `scripts/`, `measure_aws/` | [Lambda (main)](docs/infra/lambda/overview.md) · [Fargate (nhánh `fargate`)](docs/infra/fargate/overview.md) |
| Kết quả lưu sẵn | `src/geolife_api/precompute/` | [precompute](docs/infra/lambda/precompute/precompute.md) |
| Monitoring | `src/geolife_api/monitoring/` | [monitoring](docs/infra/lambda/monitoring/monitoring.md) · [drift](docs/infra/lambda/monitoring/drift.md) |

<details>
<summary><b>Cấu trúc repo</b></summary>

```text
.
├── src/
│   ├── geolife/        # thuật toán theo thứ tự pipeline: io, preprocess, timezone, calendar,
│   │                   # models/ (base, stay_point, dbscan), home_office, confidence, evaluation, run;
│   │                   # tuning/ (phép đo khi chọn tham số); register / publish (phát hành model)
│   ├── geolife_api/    # nội dung image Lambda: app/ (FastAPI, nạp model, nguồn điểm S3 / local),
│   │                   # jobs/ (hàng đợi, worker), precompute/ (bảng kết quả lưu sẵn, dispatcher, reader),
│   │                   # monitoring/ (log dự đoán + EMF, job drift), lambda_handlers
│   └── geolife_ops/    # công cụ máy dev: export_points, drift_scenarios, drift_baseline
├── scripts/            # promote.py, canary_check.py, run_job.py, precompute.py
├── infra/              # Terraform: bootstrap, foundation, app
├── docker/             # Dockerfile của API
├── measure_aws/        # phép đo trên AWS (py + notebook)
├── EDA/ · preprocess/ · models_tuning/ · results/   # notebook và kết quả theo version
├── tests/              # parity, MLflow model, publish, ops/, api/ (moto), integration/ (theo API_URL)
└── data/               # không commit: Geolife_Trajectories/, preprocess/v_<n>/, serving/v_<n>/
```

</details>

---

## 💻 Chạy ở local

Local chỉ dùng để kiểm code chạy được; số đo đều lấy trên AWS.

```bash
uv sync
```

```bash
make env
```

Điền `.env` theo `.env.example`: host và personal access token của workspace Databricks (có Unity Catalog, Free Edition đủ dùng), đường dẫn experiment, tên model `catalog.schema.model` (schema phải có sẵn).

```bash
make test
```

`make test-all` thêm test parity trên toàn bộ dữ liệu và test với API đang chạy (`API_URL`).

Chạy API ở `http://localhost:8000` với điểm ở `data/serving/v_1/` (`make serving-points`) và `MODEL_URI` trong `.env`:

```bash
make api
```

API ở local không có bảng kết quả lưu sẵn: `POST` không ghi gì, và `GET /v1/users/{userId}/prediction` (route riêng tới function reader trên AWS) trả `404`.
