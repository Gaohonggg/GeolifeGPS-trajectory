# Lệnh chạy từ gốc repo.

.PHONY: env test test-all serving-points drift-points api

env:            ## tạo .env lần đầu
	@test -f .env || cp .env.example .env

serving-points: ## dựng điểm theo user cho API (data/serving/v_1/) từ data/preprocess/v_1/
	uv run python -m geolife_ops.export_points build --version 1

drift-points: serving-points  ## dựng data/serving/v_2/ = v_1 + user mô phỏng drift (geolife_ops.drift_scenarios)
	uv run python -m geolife_ops.drift_scenarios build

# Mặc định đọc bản dựng ở local; đọc từ S3: make api POINTS_URI=s3://geolife-<account_id>-artifacts/data/serving/v_1
POINTS_URI ?= $(CURDIR)/data/serving/v_1

api: env        ## chạy API ở local (http://localhost:8000); MODEL_URI và Databricks đọc từ .env
	POINTS_URI=$(POINTS_URI) uv run --env-file .env uvicorn --factory geolife_api.app.main:create_app --port 8000

test:           ## test nhanh
	uv run pytest -m "not slow and not integration"

test-all:       ## thêm parity toàn bộ dữ liệu + test với API đang chạy (API_URL)
	uv run pytest

# ---- AWS ----
# aws CLI, Terraform và boto3 đều đọc hai biến này; đổi bằng `make <lệnh> AWS_PROFILE=...`
export AWS_PROFILE ?= geolife-dev
export AWS_REGION  ?= ap-southeast-1

# Gán bằng `=` để chỉ gọi aws khi lệnh cần tới.
# GNU make 3.81 (bản đi kèm macOS) không truyền biến export vào $(shell), nên profile được truyền tường minh.
AWS_ACCOUNT = $(shell AWS_PROFILE=$(AWS_PROFILE) aws sts get-caller-identity --query Account --output text)
ECR_HOST    = $(AWS_ACCOUNT).dkr.ecr.$(AWS_REGION).amazonaws.com
ECR_REPO    = $(ECR_HOST)/geolife-api
GIT_SHA     = $(shell git rev-parse --short=12 HEAD)
IMAGE       = geolife-api:$(GIT_SHA)

.PHONY: aws-whoami aws-build aws-push aws-export-points aws-export-drift-points aws-publish-model aws-promote \
	aws-deploy aws-url aws-smoke aws-pause aws-resume aws-call-challenger aws-canary-check aws-canary-check-async aws-job aws-job-watch aws-dlq aws-load \
	aws-dashboard aws-alarms aws-drift-baseline aws-drift aws-precompute aws-precompute-status

aws-whoami:     ## tài khoản và user đang dùng
	aws sts get-caller-identity

# Lambda chỉ nhận image một nền tảng: build linux/arm64 (Graviton) thành một manifest, không đính kèm provenance / SBOM.
aws-build:      ## build image của API, tag theo git SHA
	docker buildx build --platform linux/arm64 --provenance=false --sbom=false -f docker/api.Dockerfile -t $(IMAGE) --load .

aws-push: aws-build  ## push image lên ECR; từ chối khi còn thay đổi chưa commit (tag phải đúng với code)
	@test -z "$$(git status --porcelain)" || { echo "còn thay đổi chưa commit: tag $(GIT_SHA) sẽ không đúng với image"; exit 1; }
	aws ecr get-login-password | docker login --username AWS --password-stdin $(ECR_HOST)
	docker tag $(IMAGE) $(ECR_REPO):$(GIT_SHA)
	docker push $(ECR_REPO):$(GIT_SHA)

aws-export-points: serving-points  ## upload data/serving/v_1/ lên S3, manifest ghi sau cùng; đã có thì không ghi gì
	uv run python -m geolife_ops.export_points upload --version 1

aws-export-drift-points: drift-points  ## upload data/serving/v_2/ lên S3, như aws-export-points
	uv run python -m geolife_ops.export_points upload --version 2

aws-publish-model:  ## sao một version từ registry sang S3 kèm manifest: make aws-publish-model V=4
	@test -n "$(V)" || { echo "thiếu V, vd. make aws-publish-model V=4"; exit 1; }
	uv run python -m geolife.publish --version $(V)

aws-promote:    ## live theo @champion, challenger theo @challenger: phát hành lên S3, đóng Lambda version nếu thiếu, apply stack app
	uv run python scripts/promote.py $(ARGS)

# ---- Stack app: function Lambda + HTTP API; không tính tiền khi không có request nên không phải huỷ sau mỗi phiên ----
APP      = terraform -chdir=infra/app
API_URL  = $(shell AWS_PROFILE=$(AWS_PROFILE) $(APP) output -raw url 2>/dev/null)
SMOKE_USER ?= 83
PAUSE_VARS = infra/app/pause.auto.tfvars

aws-deploy:     ## terraform apply stack app theo tfvars hiện có (image mới, đổi cấu hình, đổi canary_weight)
	$(APP) apply

aws-url:        ## URL của HTTP API
	@echo $(API_URL)

aws-smoke:      ## gọi các endpoint qua HTTP API, kiểm mã trả về
	@test -n "$(API_URL)" || { echo "stack app chưa có (make aws-promote)"; exit 1; }
	@fail=0; \
	expect() { want=$$1; shift; code=$$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 "$$@"); \
		if [ "$$code" = "$$want" ]; then echo "ok   $$code $$*"; else echo "FAIL $$code (cần $$want) $$*"; fail=1; fi; }; \
	expect 200 $(API_URL)/v1/health; \
	expect 200 -X POST $(API_URL)/v1/users/$(SMOKE_USER)/predictions; \
	expect 200 $(API_URL)/v1/users/$(SMOKE_USER)/prediction; \
	expect 404 -X POST $(API_URL)/v1/users/999999/predictions; \
	expect 404 $(API_URL)/v1/users/999999/prediction; \
	expect 400 -X POST "$(API_URL)/v1/users/$(SMOKE_USER)/predictions?start=hom-qua"; \
	expect 404 $(API_URL)/khong-co; \
	expect 202 -X POST $(API_URL)/v1/users/$(SMOKE_USER)/prediction-jobs; \
	expect 404 $(API_URL)/v1/jobs/00000000-0000-4000-8000-000000000000; \
	exit $$fail

# Function URL của alias challenger dùng AWS_IAM: ký SigV4 bằng credential của profile đang dùng.
# Credential tạm (SSO, assume role) cần thêm header x-amz-security-token.
M ?= POST
aws-call-challenger:  ## gọi thẳng version của @challenger, không qua chia traffic: make aws-call-challenger P=/v1/users/5/predictions [M=GET]
	@test -n "$(P)" || { echo "thiếu P, vd. make aws-call-challenger P=/v1/users/5/predictions"; exit 1; }
	@eval "$$(aws configure export-credentials --format env)"; \
	curl -sS -i -X $(M) --max-time 60 --aws-sigv4 "aws:amz:$(AWS_REGION):lambda" \
		--user "$$AWS_ACCESS_KEY_ID:$$AWS_SECRET_ACCESS_KEY" \
		$${AWS_SESSION_TOKEN:+-H "x-amz-security-token: $$AWS_SESSION_TOKEN"} \
		"$$($(APP) output -raw challenger_url)$(P)"; echo

N ?= 100
aws-canary-check:  ## N request tuần tự qua HTTP API: tỉ lệ, 5xx, latency khi ấm theo Lambda version (N=100)
	uv run python scripts/canary_check.py -n $(N)

aws-canary-check-async: N = 40
aws-canary-check-async:  ## N job tuần tự qua HTTP API: tỉ lệ, lỗi, thời gian chạy khi ấm theo registry version (N=40)
	uv run python scripts/canary_check.py --async -n $(N)

U ?= 83
aws-job:        ## gửi một job qua HTTP API, in mỗi lần status / stage đổi, so với endpoint sync: make aws-job U=153 [ARGS="--poll 0.2"]
	@test -n "$(API_URL)" || { echo "stack app chưa có (make aws-promote)"; exit 1; }
	API_URL=$(API_URL) uv run python scripts/run_job.py $(U) --compare $(ARGS)

aws-job-watch:  ## theo dõi một job đã gửi: make aws-job-watch J=<job_id>
	@test -n "$(API_URL)" || { echo "stack app chưa có (make aws-promote)"; exit 1; }
	API_URL=$(API_URL) uv run python scripts/run_job.py --job $(J) $(ARGS)

aws-load:       ## load test sync và async (Locust), in bảng số liệu và vẽ biểu đồ: make aws-load [ARGS="--levels 1 20"]
	@test -n "$(API_URL)" || { echo "stack app chưa có (make aws-promote)"; exit 1; }
	API_URL=$(API_URL) uv run python measure_aws/load_test.py run --images docs/infra/lambda/images $(ARGS)

aws-precompute: ## chạy tính sẵn cho nhóm user, chờ xong: make aws-precompute [ARGS="--users 20"]
	uv run python scripts/precompute.py run $(ARGS)

aws-precompute-status:  ## item của bảng kết quả theo nguồn ghi, model version, lần chạy; hàng đợi tính sẵn và DLQ
	uv run python scripts/precompute.py status

aws-dlq:        ## số message trong hàng đợi job và DLQ (đang hiện, đang được xử lý)
	@for q in jobs_queue_url jobs_dlq_url; do \
		echo "$$q: $$(aws sqs get-queue-attributes --queue-url $$($(APP) output -raw $$q) \
			--attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
			--query 'Attributes' --output text)"; done

aws-dashboard:  ## link dashboard geolife trên console CloudWatch
	@echo "https://$(AWS_REGION).console.aws.amazon.com/cloudwatch/home?region=$(AWS_REGION)#dashboards/dashboard/geolife"

aws-alarms:     ## trạng thái các alarm của dự án
	@aws cloudwatch describe-alarms --alarm-name-prefix geolife- \
		--query 'MetricAlarms[].[StateValue,AlarmName,StateUpdatedTimestamp]' --output table

aws-drift-baseline:  ## baseline drift của registry version V từ log dự đoán trong [START, END): make aws-drift-baseline V=1 START=2026-12-01T03:00:00Z END=...
	@test -n "$(V)" -a -n "$(START)" -a -n "$(END)" || { echo "thiếu V, START hoặc END"; exit 1; }
	uv run python -m geolife_ops.drift_baseline --model-version $(V) --start $(START) --end $(END)

# Không có START / END: cửa sổ gần nhất, như lần chạy theo lịch.
aws-drift:      ## chạy job drift ngay, in PSI theo model version: make aws-drift [START=... END=...]
	@out=$$(mktemp); \
	aws lambda invoke --function-name $$($(APP) output -raw drift_function_name) --cli-binary-format raw-in-base64-out \
		--payload '{"start": "$(START)", "end": "$(END)"}' $$out > /dev/null && python3 -m json.tool $$out; \
	rm -f $$out

# Đặt reserved concurrency về 0 và tắt event source mapping bằng aws CLI để có hiệu lực ngay, không qua
# terraform plan; ghi paused vào tfvars để make aws-deploy sau đó không bật lại.
# Message gửi trong lúc tạm dừng nằm lại trên hàng đợi (giữ 4 ngày), bật lại thì worker xử lý tiếp.
aws-pause:      ## chặn mọi request và dừng worker: reserved concurrency về 0, tắt event source mapping
	echo 'paused = true' > $(PAUSE_VARS)
	aws lambda put-function-concurrency --function-name geolife-api --reserved-concurrent-executions 0
	aws lambda put-function-concurrency --function-name geolife-reader --reserved-concurrent-executions 0
	for m in jobs_mapping_uuid precompute_mapping_uuid; do \
		aws lambda update-event-source-mapping --uuid $$($(APP) output -raw $$m) --no-enabled > /dev/null; done
	aws lambda put-function-concurrency --function-name geolife-worker --reserved-concurrent-executions 0

aws-resume:     ## bật lại sau aws-pause
	echo 'paused = false' > $(PAUSE_VARS)
	aws lambda put-function-concurrency --function-name geolife-api \
		--reserved-concurrent-executions $$($(APP) output -raw api_reserved_concurrency)
	aws lambda put-function-concurrency --function-name geolife-reader \
		--reserved-concurrent-executions $$($(APP) output -raw reader_reserved_concurrency)
	aws lambda delete-function-concurrency --function-name geolife-worker
	for m in jobs_mapping_uuid precompute_mapping_uuid; do \
		aws lambda update-event-source-mapping --uuid $$($(APP) output -raw $$m) --enabled > /dev/null; done

# ---- Terraform: make tf-<lệnh> S=<stack>, vd. make tf-plan S=foundation ----
# bootstrap giữ state ở local; các stack khác lưu state trong bucket do bootstrap tạo.
TF          = terraform -chdir=infra/$(S)
STATE_BUCKET = geolife-$(AWS_ACCOUNT)-tfstate

.PHONY: tf-check tf-init tf-plan tf-apply tf-output

tf-check:
	@test -n "$(S)" -a -d "infra/$(S)" || { echo "thiếu S hoặc infra/$(S) không có, vd. make tf-plan S=foundation"; exit 1; }

tf-init: tf-check   ## terraform init cho một stack
ifeq ($(S),bootstrap)
	$(TF) init
else
	$(TF) init -backend-config="bucket=$(STATE_BUCKET)" -backend-config="region=$(AWS_REGION)"
endif

tf-plan: tf-check   ## xem thay đổi
	$(TF) plan

tf-apply: tf-check  ## áp dụng (Terraform hỏi lại trước khi tạo / sửa)
	$(TF) apply

tf-output: tf-check
	$(TF) output
