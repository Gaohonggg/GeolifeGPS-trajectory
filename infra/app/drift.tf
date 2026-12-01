# Job drift: function geolife-drift đọc log dự đoán của cửa sổ gần nhất, so với baseline của từng model version và
# phát metric DriftPSI (src/geolife_api/monitoring/drift.py). EventBridge Scheduler gọi function mỗi
# drift_rate_minutes phút; alarm khi PSI lớn nhất vượt drift_psi_threshold. Baseline do máy dev ghi vào
# monitoring/baseline/ (make aws-drift-baseline).

locals {
  baseline_prefix = "monitoring/baseline"
}

resource "aws_iam_role" "drift" {
  name = "${local.name}-drift"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Đọc log dự đoán của api và worker, đọc baseline; ghi log của chính nó. ListBucket trên prefix baseline để version
# chưa có baseline trả 404 thay vì 403.
resource "aws_iam_role_policy" "drift" {
  name = "drift"
  role = aws_iam_role.drift.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "logs:FilterLogEvents"
        Resource = ["${aws_cloudwatch_log_group.api.arn}:*", "${aws_cloudwatch_log_group.worker.arn}:*"]
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${local.foundation.artifacts_bucket_arn}/${local.baseline_prefix}/*"
      },
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = local.foundation.artifacts_bucket_arn
        Condition = { StringLike = { "s3:prefix" = ["${local.baseline_prefix}/*"] } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.drift.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "drift" {
  name              = "/aws/lambda/${local.name}-drift"
  retention_in_days = var.api_log_retention_days
}

# Cùng image với API, handler geolife_api.monitoring.drift.handler; không nạp model nên RAM nhỏ.
resource "aws_lambda_function" "drift" {
  function_name = "${local.name}-drift"
  role          = aws_iam_role.drift.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = var.drift_memory
  timeout       = 120

  image_config {
    entry_point = ["python", "-m", "awslambdaric"]
    command     = ["geolife_api.monitoring.drift.handler"]
  }

  environment {
    variables = {
      DRIFT_LOG_GROUPS   = join(",", [aws_cloudwatch_log_group.api.name, aws_cloudwatch_log_group.worker.name])
      DRIFT_BASELINE_URI = "s3://${local.bucket}/${local.baseline_prefix}"
      DRIFT_WINDOW_S     = tostring(var.drift_window_minutes * 60)
      DRIFT_LAG_S        = tostring(var.drift_lag_s)
    }
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.drift.name
    application_log_level = "INFO"
    system_log_level      = "INFO"
  }

  depends_on = [aws_iam_role_policy.drift]
}

# Scheduler gọi function bất đồng bộ. Lần gọi lỗi không thử lại: lần chạy kế tiếp tính lại cửa sổ gần nhất.
resource "aws_lambda_function_event_invoke_config" "drift" {
  function_name          = aws_lambda_function.drift.function_name
  maximum_retry_attempts = 0
}

resource "aws_iam_role" "drift_scheduler" {
  name = "${local.name}-drift-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.me.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "drift_scheduler" {
  name = "invoke-drift"
  role = aws_iam_role.drift_scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.drift.arn
    }]
  })
}

resource "aws_scheduler_schedule" "drift" {
  name                = "${local.name}-drift"
  schedule_expression = "rate(${var.drift_rate_minutes} minutes)"
  state               = var.drift_enabled ? "ENABLED" : "DISABLED"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.drift.arn
    role_arn = aws_iam_role.drift_scheduler.arn
    input    = "{}" # không có start / end: function đọc cửa sổ gần nhất
    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}

# Metric DriftPSI không dimension: PSI lớn nhất trên mọi model version và mọi trường được so trong một lần chạy.
# Lần chạy không đủ mẫu thì không có datapoint: coi là bình thường (notBreaching), như các alarm khác.
resource "aws_cloudwatch_metric_alarm" "drift" {
  alarm_name          = "${local.name}-drift-psi"
  alarm_description   = "PSI của input / output so với baseline trên ${var.drift_psi_threshold} ở lần chạy gần nhất"
  namespace           = "Geolife"
  metric_name         = "DriftPSI"
  statistic           = "Maximum"
  period              = var.drift_rate_minutes * 60
  evaluation_periods  = 1
  threshold           = var.drift_psi_threshold
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}
