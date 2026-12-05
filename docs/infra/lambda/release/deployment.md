# Phát hành code và model

Một thay đổi đi tới traffic thật qua ba lớp: thứ được đóng gói (image, bản phát hành model), bản chụp bất biến (Lambda version), và con trỏ (alias). Rollback là đổi con trỏ, không build lại. Chia traffic giữa hai model: [`deploy_strategies.md`](deploy_strategies.md).

## 1. Hai thứ được phát hành

| | Code | Model |
| --- | --- | --- |
| Là gì | Image `geolife-api`: app FastAPI, handler, thư viện serve | Một registry version: thư mục MLflow model chứa code thuật toán, `config.yaml`, signature |
| Đánh số | Tag = git SHA 12 ký tự; Lambda ghim theo digest | Số version trên registry (1 = `stay_point` v1, 3 = `dbscan` v1…) |
| Bất biến | ECR `IMMUTABLE` | Bản sao trên S3 `models/<model>/v=<n>/`, `manifest.json` ghi sau cùng, không ghi lại |
| Lệnh | `make aws-push` | `geolife.register` (notebook tuning) → gắn alias → `make aws-promote` |

Image không chứa package `geolife`: code thuật toán đi kèm model, nên một image chạy được mọi registry version và đổi model không phải build image.

## 2. Function, Lambda version, alias

- Hai function chạy model: `geolife-api` và `geolife-worker`.
- Mỗi **Lambda version** là bản chụp bất biến của function: một image, một `MODEL_URI`, cùng RAM, timeout, biến môi trường lúc đóng. Đánh số tăng dần, không sửa.
- **Alias** trỏ vào một version, hoặc chia trọng số giữa hai version. `live` là alias được gọi (API Gateway, event source mapping, reader khi trượt); `challenger` là alias của model đang thử, gọi thẳng qua Function URL.
- `$LATEST` là cấu hình làm việc mà Terraform sửa; cấu hình đổi thì Lambda đóng (publish) một version mới (`publish = true`).

```mermaid
flowchart LR
  tf["Terraform<br/>(image, MODEL_URI, RAM…)"] --> latest["$LATEST<br/>cấu hình làm việc"]
  latest -->|"cấu hình đổi → đóng version"| versions
  subgraph versions["Lambda version của geolife-api"]
    v1["…"] ~~~ v24["24<br/>984801742c54 · v3"] ~~~ v25["25<br/>984801742c54 · v1"]
  end
  live(["alias live"]) -->|"80%"| v25
  live -->|"20%"| v24
  chal(["alias challenger"]) --> v24
  apigw{{"API Gateway"}} --> live
  reader["geolife-reader (trượt)"] --> live
```

Mỗi Lambda version có execution environment riêng: chuyển alias sang version khác thì request đầu tới version đó có cold start. Hai function dùng chung `latest_model_version` cho `$LATEST`, nên mỗi lần đóng version xảy ra ở cả hai function.

Trạng thái hiện tại nằm trong [`infra/app/models.auto.tfvars.json`](../../../../infra/app/models.auto.tfvars.json); `git log` của file này là lịch sử deploy.

## 3. `make aws-promote`

[`scripts/promote.py`](../../../../scripts/promote.py): registry quyết định *model nào* đóng vai gì; promote quyết định mỗi alias trỏ vào *Lambda version nào*.

```mermaid
sequenceDiagram
  participant P as promote.py
  participant R as Registry
  participant S3
  participant TF as terraform apply
  participant L as Lambda

  P->>R: @champion, @challenger → số version
  P->>S3: có models/…/v=<n>/manifest.json? thiếu thì geolife.publish
  P->>TF: apply (đưa $LATEST theo code, image mới nhất)
  TF->>L: $LATEST đổi thì đóng version mới
  P->>L: ListVersionsByFunction + GetFunction: cấu hình của từng version
  Note over P: tìm version cho live, rồi cho challenger
  opt không có version phù hợp
    P->>TF: latest_model_version = model cần, apply
    TF->>L: MODEL_URI đổi → đóng version mới
  end
  P->>TF: ghi live, challenger vào models.auto.tfvars.json, apply
  TF->>L: UpdateAlias (version, trọng số)
```

1. Đọc `@champion` / `@challenger`. Không có `@champion` thì dừng; `@challenger` trùng `@champion` coi như không có.
2. Phát hành lên S3 version còn thiếu: tải thư mục MLflow model, upload, ghi `manifest.json` sau cùng bằng conditional write.
3. `terraform apply` để `$LATEST` khớp code (image mới nhất, RAM, timeout…).
4. **Alias `live` theo `@champion`:** tìm version cùng cấu hình với `$LATEST` (trừ `MODEL_URI`) và chứa model của `@champion`, ưu tiên version `live` đang trỏ → version `challenger` đang trỏ → mới nhất còn lại. Không có thì đóng version mới.
5. **Alias `challenger`:** không có `@challenger` thì trùng `live`; có thì tìm hoặc đóng version như bước 4, `live` chia `canary_weight` % sang.
6. Ghi `models.auto.tfvars.json`, apply: alias đổi trong vài giây.

| Lựa chọn | Lý do |
| --- | --- |
| So cả cấu hình, không chỉ image và model | Đổi RAM hay timeout cũng phải tới traffic thật; chỉ so image và model thì promote dùng lại version có RAM cũ |
| Ưu tiên version alias đang trỏ vào | Đã có environment ấm, tránh cold start không cần thiết |
| Lambda không tự dùng lại version trùng cấu hình | Trở lại một cấu hình cũ vẫn đóng version mới; việc tìm version cũ là của promote |

## 4. Tình huống thường gặp

| Muốn | Làm | Kết quả |
| --- | --- | --- |
| Đưa code mới ra traffic | Commit → `make aws-push` → `make aws-promote` | Version mới cho mỗi alias với image mới, cùng model; tỉ lệ canary giữ nguyên |
| Đưa model mới ra traffic | Gắn alias trên registry → `make aws-promote` | Xem [`deploy_strategies.md`](deploy_strategies.md) mục 4 |
| Đổi RAM, timeout, biến môi trường | Sửa `variables.tf` → `make aws-promote` | `make aws-deploy` một mình chỉ đóng version, alias vẫn trỏ vào version cũ |
| Đổi tỉ lệ canary | Sửa `canary.auto.tfvars` → `make aws-deploy` | Trọng số đổi ngay ở cả hai function, không đóng version |
| Đổi reserved concurrency, throttling, retention | Sửa biến → `make aws-deploy` | Không phải cấu hình của Lambda version |
| Rollback model | Chuyển `@champion` về version cũ → `make aws-promote` | Trỏ `live` vào version cũ cùng image hiện tại |
| Rollback code | Revert commit → `make aws-push` → `make aws-promote` | Version mới với image của code cũ |
| Chặn mọi request ngay | `make aws-pause` / `make aws-resume` | Reserved concurrency về 0; client nhận `503` |

**Giới hạn của rollback.** ECR chỉ giữ 5 image có tag gần nhất. Lambda version dùng image đã bị xoá thì không chạy được nữa.

## 5. Lưu ở đâu

| Thứ | Nơi lưu |
| --- | --- |
| Model (registry version n) | S3 `models/geolife_home_office/v=<n>/model/` + `manifest.json` |
| Dữ liệu điểm | S3 `data/serving/v_<n>/points/user=<id>.parquet` |
| Code | ECR `geolife-api:<git-sha>` |
| Lambda version, alias | Dịch vụ Lambda: version chứa *địa chỉ* model (`MODEL_URI`), không chứa file model |
| Trạng thái mong muốn | Git: `models.auto.tfvars.json`, `canary.auto.tfvars` |
| Trạng thái đã tạo | S3 `geolife-<account_id>-tfstate`, key `app/terraform.tfstate` |
