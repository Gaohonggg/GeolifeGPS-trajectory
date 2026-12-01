# GeoLife: phát hiện nơi ở và nơi làm việc từ GPS

Từ quỹ đạo GPS của bộ [GeoLife Trajectories 1.3](https://www.microsoft.com/en-us/research/publication/geolife-gps-trajectory-dataset-user-guide/),
suy ra **home** và **office** của từng user. Dataset không có nhãn home / office.

```
.plt thô ─► EDA ─► preprocess v_n ─► model <tên> v_k ─► stay ─► place ─► home / office ─► MLflow registry ─► AWS Lambda
            (thô)   (làm sạch,         (tham số chọn
                     dev / holdout)     bằng tuning trên dev)
```

| Giai đoạn | Code / notebook | Tài liệu |
| --- | --- | --- |
| Dữ liệu & EDA | `EDA/01`–`05` | [gps_data_preprocessing](docs/gps_data_preprocessing.md) · [eda_findings](docs/eda_findings.md) |
| Preprocess | `preprocess/v_1/` | [preprocess_v1](docs/preprocess_v1.md) |
| Đánh giá | `src/geolife/evaluation.py` | [evaluation](docs/evaluation.md) · [confidence](docs/confidence.md) |
| Model & tuning | `models_tuning/<tên>/v_<k>/` | [stay_point v1](docs/models/stay_point_v1.md) · [v2](docs/models/stay_point_v2.md) · [dbscan v1](docs/models/dbscan_v1.md) · [v2](docs/models/dbscan_v2.md) |
| API | `src/geolife_api/` | [api_design](docs/api_design.md) · [openapi.yaml](docs/openapi.yaml) |
| Hạ tầng AWS | `infra/`, `scripts/`, `measure_aws/` | [Lambda (main)](docs/infra/lambda/overview.md) · [Fargate (nhánh `fargate`)](docs/infra/fargate/overview.md) |

---

## 1. Hạ tầng AWS (Lambda, nhánh `main`)

API chạy trên AWS Lambda sau HTTP API Gateway, đọc model đã phát hành và dữ liệu điểm theo user trên S3.
Đọc từ [`docs/infra/lambda/overview.md`](docs/infra/lambda/overview.md): kiến trúc, dữ liệu trên S3, phát hành và
canary, sync / async, monitoring và drift, cấu hình, số đo, kiến thức nền.

**Terraform** (`infra/`), mỗi thư mục một stack:

| Stack | Nội dung |
| --- | --- |
| `bootstrap` | bucket state |
| `foundation` | bucket artifacts, ECR, budget |
| `app` | function Lambda (alias `live` / `challenger`), Function URL, HTTP API, SQS + DynamoDB + function worker, alarm, SNS, dashboard, job drift theo lịch |

### Quy trình phát hành

| Bước | Lệnh | Việc làm |
| --- | --- | --- |
| 1. Dữ liệu điểm | `make aws-export-points` | dựng điểm theo user từ `data/preprocess/v_1/`, upload lên `s3://geolife-<account_id>-artifacts/data/serving/v_1/` ([serving_data](docs/infra/lambda/serving/serving_data.md)) |
| | `make aws-export-drift-points` | `data/serving/v_2/` = `v_1` + hai bản biến đổi của mỗi user để thử drift; API đang đọc bản này ([drift §6](docs/infra/lambda/monitoring/drift.md)) |
| 2. Image | `make aws-build` | build `docker/api.Dockerfile` cho `linux/arm64`, tag theo git SHA |
| | `make aws-push` | đẩy lên ECR; từ chối khi còn thay đổi chưa commit |
| 3. Promote | `make aws-promote` | đọc `@champion` / `@challenger` trên registry, phát hành lên S3 version còn thiếu, đưa alias `live` lên Lambda version của `@champion` và chia `canary_weight` % (`infra/app/canary.auto.tfvars`) sang `@challenger` |
| 4. Kiểm tra | `make aws-smoke` · `make aws-canary-check` | gọi các endpoint; đo tỉ lệ, 5xx, latency theo Lambda version |
| Dừng khẩn | `make aws-pause` / `make aws-resume` | chặn mọi request và dừng worker / bật lại |

Quy trình đầy đủ: [`release/deployment.md`](docs/infra/lambda/release/deployment.md). Đường đi của một request:
[`serving/request_flow.md`](docs/infra/lambda/serving/request_flow.md).

### Vận hành và đo đạc

| Lệnh | Việc làm |
| --- | --- |
| `make aws-job U=83` | gửi một job async, poll tới khi xong, so với endpoint sync |
| `make aws-load` | load test sync và async (Locust) |
| `make aws-dashboard` · `make aws-alarms` · `make aws-dlq` | dashboard CloudWatch, trạng thái alarm, hàng đợi job và DLQ |
| `make aws-drift-baseline` · `make aws-drift` | dựng baseline drift, chạy job drift (PSI theo model version) |

Mọi số đo trong `docs/` lấy trên AWS bằng `measure_aws/` (`monitoring.ipynb`, `drift.ipynb`, load test);
kết quả thô ở `measure_aws/results/` (không commit). Phương án ECS Fargate + RDS (nhánh `fargate`, chỉ để đọc) ở
[`docs/infra/fargate/`](docs/infra/fargate/overview.md).

---

## 2. Dữ liệu và preprocess

- **EDA** (`EDA/01`–`05`): chỉ phân tích dữ liệu thô, đọc thẳng file `.plt`; không chạy giải thuật. Hình ở `EDA/figures/`.
- **Preprocess** (`preprocess/v_<n>/`): `config.yaml` + `preprocess.ipynb`, gọi hàm trong `src/geolife/preprocess.py`,
  in mẫu kiểm tra sau mỗi bước. Output ở `data/preprocess/v_<n>/`, chia `dev` / `holdout`.

```bash
uv run jupyter nbconvert --to notebook --execute --inplace preprocess/v_1/preprocess.ipynb
```

## 3. Model, tuning và registry

| Model | Ý tưởng | Registry version |
| --- | --- | --- |
| `stay_point` v1 | stay point, neo cố định ở điểm đầu | 1 |
| `stay_point` v2 | neo động: tâm các điểm đã nhận | 2 |
| `dbscan` v1 | DBSCAN trên ô lưới, trọng số thời gian; toạ độ ô = tâm hình học | 3 |
| `dbscan` v2 | toạ độ ô = trung bình có trọng số thời gian của các điểm trong ô | 4 |

Mỗi `models_tuning/<tên>/v_<k>/` có `config.yaml` (tham số + `data_version`) và `tuning.ipynb`: chọn từng tham số trên
`dev`, ô cuối eval trên `holdout` rồi đăng ký lên MLflow trên Databricks (version đã đăng ký thì bỏ qua). Kết quả ở
`results/data_v<n>/<tên>_v<k>/<split>/` (`predictions.csv`, `metrics.json`).

```bash
uv run jupyter nbconvert --to notebook --execute --inplace models_tuning/stay_point/v_1/tuning.ipynb
```

Chỉ eval lại trên `holdout`:

```bash
uv run python -m geolife.run --model stay_point --version 1 --split holdout
```

**Registry.** Mọi thuật toán chung một registered model trong Unity Catalog (`MLFLOW_MODEL_NAME`, vd.
`workspace.geolife.geolife_home_office`); version là thứ tự đăng ký, tag `algorithm` và `config_version` cho biết
thuật toán và config. Một version chứa code thuật toán, `config.yaml` và signature input / output, nên image của API
không chứa code `geolife`. Thêm thuật toán mới: thêm vào `REGISTRY` trong `src/geolife/models/__init__.py` và tạo
`models_tuning/<tên>/v_<k>/`.

**Quản lý version.** Preprocess và model đều có version riêng, mỗi version là một thư mục có `config.yaml`. Version đã
có kết quả thì không sửa: đổi tham số thì tạo version mới.

---

## Cấu trúc repo

| Đường dẫn | Nội dung |
| --- | --- |
| `src/geolife/` | thuật toán theo thứ tự pipeline: `io`, `preprocess`, `timezone`, `calendar`, `models/` (`base` là interface; `stay_point`, `dbscan`), `home_office`, `confidence`, `evaluation`, `run`; `tuning/` là phép đo khi chọn tham số; `register` / `publish` để phát hành model |
| `src/geolife_api/` | toàn bộ nội dung image Lambda: `app/` (FastAPI, nạp model, nguồn điểm S3 / local), `jobs/` (hàng đợi và worker), `monitoring/` (log dự đoán + EMF, job drift), `lambda_handlers` (`api` qua Mangum, `worker` từ SQS) |
| `src/geolife_ops/` | công cụ máy dev: `export_points`, `drift_scenarios`, `drift_baseline` |
| `scripts/` | `promote.py`, `canary_check.py`, `run_job.py` |
| `infra/` · `docker/` · `measure_aws/` | Terraform, Dockerfile của API, phép đo trên AWS |
| `EDA/` · `preprocess/` · `models_tuning/` · `results/` | notebook và kết quả theo version |
| `tests/` | parity, MLflow model, publish, `ops/`, `api/` (moto cho DynamoDB / SQS), `integration/` (theo `API_URL`) |
| `data/` | không commit: `Geolife_Trajectories/` (gốc), `preprocess/v_<n>/`, `serving/v_<n>/` |

---

## Chạy ở local

Local chỉ dùng để kiểm code chạy được; số đo đều lấy trên AWS.

```bash
uv sync
```

```bash
make env
```

Điền `.env` theo `.env.example`: host và personal access token của workspace Databricks (có Unity Catalog, Free Edition
đủ dùng), đường dẫn experiment, tên model `catalog.schema.model` (schema phải có sẵn).

```bash
make test
```

`make test-all` thêm test parity trên toàn bộ dữ liệu và test với API đang chạy (`API_URL`).

Chạy API ở `http://localhost:8000` với điểm ở `data/serving/v_1/` (`make serving-points`) và `MODEL_URI` trong `.env`:

```bash
make api
```
