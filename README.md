# GeoLife: phát hiện nơi ở và nơi làm việc từ GPS

Từ quỹ đạo GPS của bộ [GeoLife Trajectories 1.3](https://www.microsoft.com/en-us/research/publication/geolife-gps-trajectory-dataset-user-guide/), suy ra home và office của từng user. Dataset không có nhãn home/office.

## Pipeline

```
.plt thô ──► EDA (chỉ dữ liệu thô) ──► preprocess v_n ──► model <tên> v_k ──► stay ──► place ──► home / office
                                         (làm sạch, chia      (tham số chọn bằng
                                          dev / holdout)        tuning trên dev)
```

## Cấu trúc repo

| Đường dẫn | Nội dung |
| --- | --- |
| `src/geolife/` | Code thuật toán và công cụ phát hành model (`register` vào registry, `publish` sang S3), theo thứ tự pipeline: `io`, `preprocess`, `timezone`, `calendar`, `models/` (mỗi model một file chứa thuật toán của nó: `stay_point`, `dbscan`; `base` là interface và hợp đồng dữ liệu chung), `home_office`, `confidence`, `evaluation`, `run`; `tuning/` chứa các phép đo khi chọn tham số (`common` dùng chung, mỗi model một file) |
| `EDA/` | Notebook `01`–`05`, chỉ phân tích dữ liệu thô (đọc thẳng file `.plt`). Hình ở `EDA/figures/` |
| `preprocess/v_<n>/` | `config.yaml` + `preprocess.ipynb` (gọi hàm trong `src/geolife/preprocess.py`, in mẫu kiểm tra sau mỗi bước) |
| `models_tuning/<tên>/v_<k>/` | `config.yaml` (tham số + version dữ liệu) + `tuning.ipynb` (cách chọn từng tham số, chạy trên `dev`) |
| `results/data_v<n>/<tên>_v<k>/<split>/` | `predictions.csv`, `metrics.json` của một lần chạy |
| `docs/` | Tài liệu, đọc theo thứ tự bên dưới; `openapi.yaml` là contract của API |
| `src/geolife_api/` | Code chạy trên AWS Lambda (toàn bộ nội dung của image), theo contract `docs/openapi.yaml`. `app/`: app FastAPI (`main` là phần HTTP, `service` là logic), nạp model từ MLflow registry hoặc bản phát hành trên S3 (`model`), nguồn điểm (`points.S3PointStore` trên S3 hoặc thư mục local). `jobs/`: bảng / hàng đợi job (`store`) và worker (`worker`). `monitoring/`: dòng log dự đoán kèm metric EMF (`prediction_log`), job drift (`drift`). `lambda_handlers`: handler của function `api` (event của API Gateway → FastAPI qua Mangum) và `worker` (job từ hàng đợi SQS) |
| `src/geolife_ops/` | Công cụ chạy ở máy dev, không vào image hay model: dựng điểm theo user cho API và upload lên S3 (`export_points`), dựng bản dữ liệu có user mô phỏng drift (`drift_scenarios`), dựng baseline drift (`drift_baseline`) |
| `docker/` | `api.Dockerfile`: image của API trên Lambda (`linux/arm64`, chỉ chứa `geolife_api`) |
| `scripts/` | `promote.py`: đổi alias `@champion` / `@challenger` trên registry thành Lambda version cho alias `live` / `challenger` (phát hành lên S3 và đóng Lambda version nếu thiếu); `canary_check.py`: đo một canary qua HTTP API theo Lambda version; `run_job.py`: gửi một job, poll, so với response sync |
| `measure_aws/` | Phép đo trên AWS: hàm dùng chung (`aws.py`, `load_test.py` + `locustfile.py` cho load test, `measure_lambda_latency.py`) và notebook đo (`monitoring.ipynb`, `drift.ipynb`); bảng và hình trong `docs/infra/lambda/` lấy từ đây. Kết quả thô ở `measure_aws/results/` (không commit) |
| `infra/` | Terraform, mỗi thư mục một stack: `bootstrap` (bucket state), `foundation` (bucket artifacts, ECR, budget), `app` (function Lambda, alias `live` / `challenger`, Function URL, HTTP API, hàng đợi SQS, bảng DynamoDB, function worker; alarm, SNS, dashboard; job drift theo lịch) |
| `.env.example` | Biến môi trường ở local (token Databricks, MLflow); `make env` copy thành `.env` (không commit) |
| `tests/` | `test_parity` (chạy từng user, đọc từ `points.parquet` và từ bản dựng cho API, khớp kết quả chạy hàng loạt), `test_mlflow_model`, `test_publish`, `ops/` (`geolife_ops`: dựng và upload dữ liệu điểm), `api/` (HTTP với nguồn điểm / model giả; handler Lambda với event mẫu của API Gateway; `S3PointStore`; job và worker với DynamoDB / SQS giả của moto; dòng log dự đoán; PSI và job drift), `integration/` (với API đang chạy, theo `API_URL`) |
| `data/` | Không commit. `Geolife_Trajectories/` là dữ liệu gốc; `preprocess/v_<n>/` là output của từng version preprocess; `serving/v_<n>/` là điểm theo user cho API: `v_1` dựng từ `preprocess/v_1/`, `v_2` là `v_1` cộng user mô phỏng drift |

**Quản lý version:** preprocess và model đều có version riêng, mỗi version là một thư mục có `config.yaml`. Khi đã có kết quả dựa trên một version thì không
sửa version đó nữa: đổi tham số thì tạo version mới. Config của model ghi `data_version` để biết nó được tuning trên dữ liệu nào.

## Thứ tự đọc

1. [`docs/gps_data_preprocessing.md`](docs/gps_data_preprocessing.md): kiến thức nền về dữ liệu GPS thô.
2. [`docs/eda_findings.md`](docs/eda_findings.md): insight từ EDA trên dữ liệu thô.
3. [`docs/preprocess_v1.md`](docs/preprocess_v1.md): pipeline làm sạch, bằng chứng của từng quy tắc, output.
4. [`docs/evaluation.md`](docs/evaluation.md): chỉ số, cách dùng `dev` / `holdout`, các giả định.
5. [`docs/models/stay_point_v1.md`](docs/models/stay_point_v1.md): model stay_point v1 (neo cố định ở điểm đầu), cách chọn từng tham số, kết quả holdout.
6. [`docs/models/stay_point_v2.md`](docs/models/stay_point_v2.md): model stay_point v2 (neo động: tâm các điểm đã nhận), cùng quy trình chọn tham số với v1.
7. [`docs/confidence.md`](docs/confidence.md): confidence của từng dự đoán home / office (lấy mẫu lại theo tuần), ví dụ cách tính.
8. [`docs/models/dbscan_v1.md`](docs/models/dbscan_v1.md): model dbscan v1 (DBSCAN trên ô lưới, trọng số thời gian, mỗi cụm là một place; toạ độ ô = tâm hình học), cách chọn từng tham số, kết quả holdout.
9. [`docs/models/dbscan_v2.md`](docs/models/dbscan_v2.md): model dbscan v2 (toạ độ ô = trung bình có trọng số thời gian của các điểm trong ô), cùng quy trình chọn tham số với dbscan v1.
10. [`docs/api_design.md`](docs/api_design.md): nguyên tắc của contract [`docs/openapi.yaml`](docs/openapi.yaml): contract-first, version của API và của model, dạng lỗi, abstain không phải lỗi.
11. [`docs/infra/fargate/`](docs/infra/fargate/overview.md): phương án triển khai bằng ECS Fargate + RDS (code ở nhánh `fargate`): hạ tầng qua sơ đồ, giá trị cấu hình của từng stack ([`config_relation.md`](docs/infra/fargate/config_relation.md)), kiến thức nền ([`knowledges.md`](docs/infra/fargate/knowledges.md)), số đo RAM và thời gian để chọn cỡ task ([`task_sizing.md`](docs/infra/fargate/task_sizing.md)).
12. [`docs/infra/lambda/`](docs/infra/lambda/overview.md): phương án AWS Lambda đang chạy (nhánh `main`): kiến trúc, dữ liệu trên S3, phát hành và canary, sync / async, monitoring và drift, cấu hình, số đo, kiến thức nền. Bắt đầu từ [`overview.md`](docs/infra/lambda/overview.md); trang này có danh sách các trang còn lại.

## Chạy lại

```bash
uv sync
```

```bash
uv run jupyter nbconvert --to notebook --execute --inplace preprocess/v_1/preprocess.ipynb
```

Notebook tuning chọn tham số trên `dev`, ô cuối eval trên `holdout` rồi đăng ký version đó lên MLflow trên Databricks
(cần các biến Databricks / MLflow trong `.env`, xem phần dưới); version đã đăng ký thì bỏ qua.

```bash
uv run jupyter nbconvert --to notebook --execute --inplace models_tuning/stay_point/v_1/tuning.ipynb
```

Chỉ eval lại trên `holdout`, không chạy lại notebook:

```bash
uv run python -m geolife.run --model stay_point --version 1 --split holdout
```

Các notebook EDA chạy từ thư mục `EDA/` theo cùng cách.

## Model registry

Cần `uv` và một workspace Databricks có Unity Catalog (Free Edition đủ dùng). Điền `.env` theo `.env.example`
(`make env`): host và personal access token của workspace, đường dẫn experiment, tên model `catalog.schema.model`
(schema phải có sẵn). Các notebook tuning đăng ký model vào registry; `make test` chạy test nhanh, `make test-all`
thêm test parity trên toàn bộ dữ liệu và test với API đang chạy (`API_URL`).

Mọi thuật toán chung một registered model (`MLFLOW_MODEL_NAME`, vd. `workspace.geolife.geolife_home_office`) trong
Unity Catalog; version của registry là thứ tự đăng
ký (hiện tại: 1 = `stay_point` v1, 2 = `stay_point` v2, 3 = `dbscan` v1, 4 = `dbscan` v2), tag `algorithm` và
`config_version` của mỗi version cho biết nó là thuật toán, config nào. Một version chứa code thuật toán và
`config.yaml` của nó cùng signature (cột và kiểu của input / output), nên image của API không chứa code `geolife`. Thuật toán mới chỉ cần thêm vào `REGISTRY` trong
`src/geolife/models/__init__.py` và có `models_tuning/<tên>/v_<k>/` (notebook kết thúc bằng ô eval + đăng ký như các
version hiện có).


## Dữ liệu điểm cho API

Dựng điểm theo user từ `data/preprocess/v_1/` rồi upload lên `s3://geolife-<account_id>-artifacts/data/serving/v_1/`;
chi tiết ở [`docs/infra/lambda/serving/serving_data.md`](docs/infra/lambda/serving/serving_data.md):

```bash
make aws-export-points
```

API đang đọc `data/serving/v_2/`: mọi file của `v_1` giữ nguyên, thêm hai bản biến đổi của mỗi user để thử phát hiện
drift ([`docs/infra/lambda/monitoring/drift.md`](docs/infra/lambda/monitoring/drift.md) mục 6):

```bash
make aws-export-drift-points
```

## Image của API

```bash
make aws-build
```

```bash
make aws-push
```

`aws-build` build `docker/api.Dockerfile` cho `linux/arm64`, tag theo git SHA; `aws-push` đẩy lên ECR và từ chối khi
còn thay đổi chưa commit. Image chạy handler `geolife_api.lambda_handlers.api`
([`docs/infra/lambda/serving/request_flow.md`](docs/infra/lambda/serving/request_flow.md)).

## API trên AWS

```bash
make aws-promote
```

`aws-promote` đọc `@champion` / `@challenger` trên registry, phát hành lên S3 version nào chưa có, rồi đưa alias `live`
(API Gateway gọi) lên Lambda version của `@champion` và chia `canary_weight` % (`infra/app/canary.auto.tfvars`) sang
Lambda version của `@challenger`. Kiểm tra bằng `make aws-smoke` và `make aws-canary-check`; chặn mọi request bằng
`make aws-pause`. Quy trình đầy đủ ở [`docs/infra/lambda/release/deployment.md`](docs/infra/lambda/release/deployment.md).

## Chạy ở local

Local chỉ dùng để kiểm code chạy được; mọi số đo trong `docs/` lấy trên AWS (`measure_aws/`).

```bash
make test
```

Chạy API ở `http://localhost:8000` với điểm dựng ở `data/serving/v_1/` (`make serving-points`) và `MODEL_URI` trong `.env`:

```bash
make api
```
