variable "region" {
  type    = string
  default = "ap-southeast-1"
}

# ---- Ghi bởi make aws-promote vào models.auto.tfvars.json ----

variable "latest_model_version" {
  type        = number
  description = "Registry version trong cấu hình làm việc ($LATEST) của function; Lambda đóng version mới từ cấu hình này mỗi khi nó đổi"
}

variable "live" {
  type = object({
    lambda_version = optional(number)
    worker_version = optional(number)
    model_version  = number
  })
  description = "Alias live: Lambda version của API và của worker nhận traffic, registry version chứa trong chúng; version null: version vừa được đóng"
}

variable "challenger" {
  type = object({
    lambda_version = number
    worker_version = optional(number)
    model_version  = number
  })
  default     = null
  description = "Alias challenger: Lambda version của API và của worker chứa model của @challenger; null hoặc trùng live: không chia traffic"
}

# ---- Sửa tay trong canary.auto.tfvars ----

variable "canary_weight" {
  type        = number
  default     = 20
  description = "Phần trăm request (API) và job (worker) của alias live chuyển sang version của challenger; 0: cắt traffic tới version mới"
  validation {
    condition     = var.canary_weight >= 0 && var.canary_weight < 100
    error_message = "canary_weight trong [0, 100): 100% sang challenger là chốt, làm bằng make aws-promote."
  }
}

# ---- Ghi bởi make aws-pause / aws-resume vào pause.auto.tfvars (không commit) ----

variable "paused" {
  type        = bool
  default     = false
  description = "true: reserved concurrency của function API và reader về 0, mọi request bị từ chối; event source mapping tắt"
}

# ---- Function API ----

variable "model_name" {
  type    = string
  default = "geolife_home_office"
}

variable "data_version" {
  type        = number
  default     = 2
  description = "Bản dữ liệu điểm theo user: s3://…/data/serving/v_<n>; v_2 = v_1 + user mô phỏng drift"
}

# 2 048 MB: request lớn nhất dùng tới 1,5 GB trên Lambda; 1 769 / 3 008 MB không nhanh hơn (docs/infra/lambda/serving/sizing.md mục 3).
variable "api_memory" {
  type    = number
  default = 2048
}

# Dưới giới hạn 30 giây của API Gateway, để request quá hạn được ghi lỗi ở Lambda.
variable "api_timeout" {
  type    = number
  default = 29
}

# Trần số request chạy cùng lúc, tức trần chi phí mỗi giờ khi URL bị gọi tràn.
variable "api_reserved_concurrency" {
  type    = number
  default = 30
}

variable "api_log_retention_days" {
  type    = number
  default = 30
}

# ---- HTTP API ----

variable "throttle_rate" {
  type        = number
  default     = 30
  description = "Request mỗi giây ở stage; vượt thì API Gateway trả 429"
}

variable "throttle_burst" {
  type    = number
  default = 60
}

# ---- Job bất đồng bộ (async.tf) ----

variable "worker_memory" {
  type        = number
  default     = 2048
  description = "Như api_memory: worker chạy cùng model trên cùng dữ liệu"
}

variable "worker_timeout" {
  type        = number
  default     = 90
  description = "Giây; visibility timeout của hàng đợi bằng 6 lần giá trị này. Job đầu tiên ngay sau khi đổi image đo được 42,7 giây (init chạy lại trong lần gọi)"
}

variable "worker_max_concurrency" {
  type        = number
  default     = 10
  description = "Số worker chạy cùng lúc tối đa (event source mapping nhận từ 2 tới 1 000)"
}

variable "job_max_receives" {
  type        = number
  default     = 3
  description = "Số lần chạy tối đa của một job; maxReceiveCount của hàng đợi là giá trị này + 1 (lần nhận cuối ghi worker_crashed)"
}

variable "job_retry_delay_s" {
  type        = number
  default     = 30
  description = "Lần thử thứ n sau lỗi tạm thời chờ n × chừng này giây"
}

variable "job_ttl_days" {
  type    = number
  default = 7
}

# ---- Kết quả lưu sẵn (precompute.tf) ----

variable "predictions_ttl_days" {
  type        = number
  default     = 7
  description = "Kết quả lưu sẵn hết hạn sau chừng này ngày kể từ lúc tính; reader không trả kết quả đã hết hạn"
}

variable "precompute_users" {
  type        = number
  default     = 100
  description = "Số user của nhóm tính sẵn, lấy mẫu từ manifest của bản dữ liệu"
}

variable "precompute_seed" {
  type        = number
  default     = 42
  description = "Seed khi lấy mẫu nhóm tính sẵn; cùng manifest và seed thì cùng nhóm"
}

variable "precompute_max_concurrency" {
  type        = number
  default     = 5
  description = "Số worker chạy message tính sẵn cùng lúc tối đa, tách khỏi worker_max_concurrency của job"
}

variable "reader_memory" {
  type        = number
  default     = 256
  description = "Reader chỉ đọc một item DynamoDB, không nạp model"
}

variable "reader_reserved_concurrency" {
  type        = number
  default     = 20
  description = "Trần số request đọc chạy cùng lúc"
}

# ---- Cảnh báo và dashboard (observability.tf) ----

variable "alert_email" {
  type        = string
  default     = null
  description = "Email nhận cảnh báo qua SNS; đặt trong terraform.tfvars (không commit). null: không gửi email"
}

variable "alarm_latency_p95_ms" {
  type        = number
  default     = 10000
  description = "Ngưỡng p95 latency của HTTP API; p95 khi ấm khoảng 2 giây, user nặng nhất chạy gần 10 giây, timeout 30 giây"
}

variable "alarm_5xx_rate_pct" {
  type    = number
  default = 1
}

variable "alarm_job_age_s" {
  type        = number
  default     = 600
  description = "Tuổi tối đa của message cũ nhất trong hàng đợi job trước khi báo động"
}

# ---- Job drift (drift.tf) ----

variable "drift_enabled" {
  type        = bool
  default     = true
  description = "false: tắt lịch chạy job drift"
}

# Cửa sổ phải đủ dài để mỗi lần chạy có vài trăm dự đoán (docs/infra/lambda/monitoring/drift.md mục 4).
# Traffic của API là các đợt replay, mỗi đợt vài trăm request trong dưới 1 phút, nên 5 phút đã chứa trọn một đợt;
# traffic rải đều thì cửa sổ phải dài theo lưu lượng. Cửa sổ dài hơn không đổi PSI của một đợt, chỉ kéo dài thời gian alarm còn kêu sau đợt đó.
variable "drift_rate_minutes" {
  type        = number
  default     = 1
  description = "Chu kỳ chạy job drift; cũng là chu kỳ của alarm drift"
}

variable "drift_window_minutes" {
  type        = number
  default     = 5
  description = "Mỗi lần chạy so log dự đoán của chừng này phút gần nhất với baseline"
}

variable "drift_lag_s" {
  type        = number
  default     = 60
  description = "Cửa sổ kết thúc trước lúc chạy chừng này giây, chờ log tới CloudWatch Logs (trễ 10–15 giây)"
}

variable "drift_psi_threshold" {
  type    = number
  default = 0.2
}

variable "drift_memory" {
  type    = number
  default = 512
}
