# Job dự đoán bất đồng bộ: bảng job (DynamoDB), hàng đợi + DLQ (SQS), function worker và event source mapping.
# Function API ghi job và gửi message (function.tf); worker nhận message, chạy model, ghi kết quả
# (src/geolife_api/jobs/store.py, src/geolife_api/jobs/worker.py). Khi không có job, chỉ còn các lần long polling rỗng của event
# source mapping tính tiền theo request SQS; worker và DynamoDB không chạy.

# Trạng thái job theo khoá job_id. On-demand: tính tiền theo lần đọc / ghi, không có công suất đặt trước.
# TTL: DynamoDB xoá item sau thời điểm expires_at (epoch giây) do API ghi lúc nhận job.
resource "aws_dynamodb_table" "jobs" {
  name         = "${local.name}-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "job_id"

  attribute {
    name = "job_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# Message nhận quá job_max_receives + 1 lần (worker lỗi tạm thời mãi, hoặc bị dừng giữa chừng) chuyển vào đây để xem lại.
resource "aws_sqs_queue" "jobs_dlq" {
  name                      = "${local.name}-jobs-dlq"
  message_retention_seconds = 14 * 86400
}

# Visibility timeout gấp 6 lần timeout của worker, theo khuyến nghị của AWS cho Lambda đọc SQS: message không hiện lại
# trong lúc worker còn chạy, kể cả khi event source mapping thử lại lần gọi bị throttle.
# Worker lỗi tạm thời thì tự đặt lại visibility để lần thử sau đến sớm hơn (job_retry_delay_s).
# maxReceiveCount dư một lần so với số lần chạy: lần nhận dư đó worker không chạy model mà ghi job failed
# (worker_crashed) nếu không lần nào ghi được kết quả, rồi message mới vào DLQ. Không có lần này thì worker bị dừng ở cả
# job_max_receives lần chạy sẽ để job ở running mãi.
resource "aws_sqs_queue" "jobs" {
  name                       = "${local.name}-jobs"
  visibility_timeout_seconds = 6 * var.worker_timeout
  message_retention_seconds  = 4 * 86400
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.jobs_dlq.arn
    maxReceiveCount     = var.job_max_receives + 1
  })
}

resource "aws_iam_role" "worker" {
  name = "${local.name}-worker"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Đọc artifacts như function API; đọc / ghi trạng thái job; nhận, xoá, đổi visibility của message ở hàng đợi job và hàng
# đợi tính sẵn; ghi kết quả tính sẵn vào bảng kết quả (precompute.tf).
resource "aws_iam_role_policy" "worker" {
  name = "worker"
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.read_artifacts, [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.jobs.arn
      },
      {
        Effect = "Allow"
        Action = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes",
        "sqs:ChangeMessageVisibility"]
        Resource = [aws_sqs_queue.jobs.arn, aws_sqs_queue.precompute.arn]
      },
      {
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = aws_dynamodb_table.predictions.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.worker.arn}:*"
      },
    ])
  })
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.name}-worker"
  retention_in_days = var.api_log_retention_days
}

# Cùng image với function API, handler worker. Như function API, mỗi Lambda version chứa một model; alias live của
# worker (dưới) chọn version cho từng message, của cả hàng đợi job lẫn hàng đợi tính sẵn.
resource "aws_lambda_function" "worker" {
  function_name = "${local.name}-worker"
  role          = aws_iam_role.worker.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = var.worker_memory
  timeout       = var.worker_timeout
  publish       = true

  # -1: không đặt trước concurrency; số job chạy cùng lúc giới hạn bằng maximum_concurrency của event source mapping.
  reserved_concurrent_executions = var.paused ? 0 : -1

  image_config {
    entry_point = ["python", "-m", "awslambdaric"]
    command     = ["geolife_api.lambda_handlers.worker"]
  }

  environment {
    variables = {
      MODEL_URI         = "s3://${local.bucket}/${local.model_prefix}/v=${var.latest_model_version}/model"
      POINTS_URI        = local.points_uri
      JOBS_TABLE        = aws_dynamodb_table.jobs.name
      JOBS_QUEUE_URL    = aws_sqs_queue.jobs.url
      JOB_MAX_RECEIVES  = tostring(var.job_max_receives)
      JOB_RETRY_DELAY_S = tostring(var.job_retry_delay_s)
      # Job running lâu hơn timeout của worker thì lần chạy đó chắc chắn đã dừng.
      JOB_STALE_S = tostring(var.worker_timeout + 30)
      # Nhánh tính sẵn (src/geolife_api/precompute/worker.py)
      PREDICTIONS_TABLE    = aws_dynamodb_table.predictions.name
      PREDICTIONS_TTL_DAYS = tostring(var.predictions_ttl_days)
      PRECOMPUTE_QUEUE_URL = aws_sqs_queue.precompute.url
    }
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.worker.name
    application_log_level = "INFO"
    system_log_level      = "INFO"
  }

  depends_on = [aws_iam_role_policy.worker]
}

locals {
  worker_live_version = var.live.worker_version != null ? tostring(var.live.worker_version) : aws_lambda_function.worker.version
  # Không có @challenger: worker không chia job.
  worker_challenger_version = (try(var.challenger.worker_version, null) != null ?
  tostring(var.challenger.worker_version) : local.worker_live_version)
  worker_canary = local.worker_challenger_version != local.worker_live_version && var.canary_weight > 0
}

# Alias live của worker, cùng tỉ lệ với alias live của API: mỗi lần event source mapping gọi worker (một job), Lambda
# chọn ngẫu nhiên version, canary_weight % sang version chứa model của @challenger. Lần nhận lại của cùng một job là
# lần gọi mới nên có thể vào version khác.
resource "aws_lambda_alias" "worker_live" {
  name             = "live"
  function_name    = aws_lambda_function.worker.function_name
  function_version = local.worker_live_version

  dynamic "routing_config" {
    for_each = local.worker_canary ? [1] : []
    content {
      additional_version_weights = { (local.worker_challenger_version) = var.canary_weight / 100 }
    }
  }
}

# Lambda đọc hàng đợi (long polling) và gọi worker qua alias live. batch_size 1: mỗi lần gọi một job, lỗi của job này
# không kéo job khác giao lại. ReportBatchItemFailures: worker báo message nào cần giao lại thay vì cả batch.
# maximum_concurrency: trần số worker chạy cùng lúc, để job dồn không chiếm hết concurrency của tài khoản.
resource "aws_lambda_event_source_mapping" "jobs" {
  event_source_arn        = aws_sqs_queue.jobs.arn
  function_name           = aws_lambda_alias.worker_live.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
  enabled                 = !var.paused

  scaling_config {
    maximum_concurrency = var.worker_max_concurrency
  }
}
