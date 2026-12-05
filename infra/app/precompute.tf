# Kết quả lưu sẵn: bảng kết quả, lần chạy tính sẵn (dispatcher → hàng đợi → worker) và function đọc (reader).
#
# - Bảng geolife-predictions: mỗi user một item, kết quả gần nhất trên toàn bộ điểm của user. Worker ghi khi chạy tính
#   sẵn; function API ghi khi request sync không có start / end và khi reader yêu cầu tính
#   (src/geolife_api/precompute/store.py).
# - Dispatcher chọn nhóm user từ manifest của bản dữ liệu và gửi mỗi user một message (make aws-precompute).
# - Hàng đợi geolife-precompute → alias live của worker: cùng chia canary_weight như job của client.
# - Reader phục vụ GET /v1/users/{userId}/prediction: một GetItem; bảng không có item dùng được thì reader gọi alias
#   live của function API tính và ghi (src/geolife_api/precompute/compute.py). Reader không nạp model.
# Khi không có lần chạy và không có request đọc, chỉ còn tiền lưu item và các lần long polling rỗng của event source
# mapping (tính theo request SQS).

locals {
  # Model mà reader chấp nhận: model của alias live, thêm model của challenger khi alias live đang chia traffic.
  serving_model_versions = distinct(concat(
    [var.live.model_version],
    local.canary || local.worker_canary ? [try(var.challenger.model_version, var.live.model_version)] : [],
  ))
}

# ---- Bảng kết quả ----

# On-demand; TTL trên expires_at (epoch giây) do người ghi đặt = lúc tính + predictions_ttl_days.
resource "aws_dynamodb_table" "predictions" {
  name         = "${local.name}-predictions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user_id"

  attribute {
    name = "user_id"
    type = "N"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# ---- Hàng đợi tính sẵn ----

resource "aws_sqs_queue" "precompute_dlq" {
  name                      = "${local.name}-precompute-dlq"
  message_retention_seconds = 14 * 86400
}

# Visibility timeout gấp 6 lần timeout của worker như hàng đợi job. Message tính sẵn không có trạng thái để đánh dấu
# khi worker bị dừng giữa chừng, nên maxReceiveCount bằng đúng số lần chạy: hết lần chạy thì message vào DLQ.
resource "aws_sqs_queue" "precompute" {
  name                       = "${local.name}-precompute"
  visibility_timeout_seconds = 6 * var.worker_timeout
  message_retention_seconds  = 4 * 86400
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.precompute_dlq.arn
    maxReceiveCount     = var.job_max_receives
  })
}

# Cùng alias live với hàng đợi job: model của từng user được chọn theo canary_weight lúc worker nhận message.
# maximum_concurrency riêng, để một lần chạy không chiếm hết worker của job từ client.
resource "aws_lambda_event_source_mapping" "precompute" {
  event_source_arn        = aws_sqs_queue.precompute.arn
  function_name           = aws_lambda_alias.worker_live.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
  enabled                 = !var.paused

  scaling_config {
    maximum_concurrency = var.precompute_max_concurrency
  }
}

# ---- Dispatcher ----

resource "aws_iam_role" "dispatch" {
  name = "${local.name}-precompute-dispatch"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Đọc manifest của bản dữ liệu (không đọc file điểm), gửi message lên hàng đợi tính sẵn.
resource "aws_iam_role_policy" "dispatch" {
  name = "dispatch"
  role = aws_iam_role.dispatch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${local.foundation.artifacts_bucket_arn}/data/serving/*/manifest.json"
      },
      {
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.precompute.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.dispatch.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "dispatch" {
  name              = "/aws/lambda/${local.name}-precompute-dispatch"
  retention_in_days = var.api_log_retention_days
}

# Gọi trực tiếp (make aws-precompute), không qua alias: function không chứa model, mỗi lần gọi dùng cấu hình mới nhất.
resource "aws_lambda_function" "dispatch" {
  function_name = "${local.name}-precompute-dispatch"
  role          = aws_iam_role.dispatch.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = 256
  timeout       = 60

  image_config {
    entry_point = ["python", "-m", "awslambdaric"]
    command     = ["geolife_api.precompute.handlers.dispatch"]
  }

  environment {
    variables = {
      POINTS_URI           = local.points_uri
      PRECOMPUTE_QUEUE_URL = aws_sqs_queue.precompute.url
      PRECOMPUTE_USERS     = tostring(var.precompute_users)
      PRECOMPUTE_SEED      = tostring(var.precompute_seed)
    }
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.dispatch.name
    application_log_level = "INFO"
    system_log_level      = "INFO"
  }

  depends_on = [aws_iam_role_policy.dispatch]
}

# ---- Reader ----

resource "aws_iam_role" "reader" {
  name = "${local.name}-reader"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Đọc bảng kết quả; gọi alias live của function API khi bảng trượt (function API ghi, reader không ghi).
resource "aws_iam_role_policy" "reader" {
  name = "reader"
  role = aws_iam_role.reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = aws_dynamodb_table.predictions.arn
      },
      {
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_alias.live.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.reader.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "reader" {
  name              = "/aws/lambda/${local.name}-reader"
  retention_in_days = var.api_log_retention_days
}

# Không chứa model nên chỉ có một version đang phục vụ. Model / bản dữ liệu đang phục vụ đổi (make aws-promote) thì
# biến môi trường đổi, Lambda đóng version mới và alias live chuyển sang.
# Timeout đủ chờ function API (api_timeout) khi bảng trượt; reader bỏ chờ sớm hơn 2 giây để còn kịp trả 503.
resource "aws_lambda_function" "reader" {
  function_name = "${local.name}-reader"
  role          = aws_iam_role.reader.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = ["arm64"]
  memory_size   = var.reader_memory
  timeout       = var.api_timeout
  publish       = true

  reserved_concurrent_executions = var.paused ? 0 : var.reader_reserved_concurrency

  image_config {
    entry_point = ["python", "-m", "awslambdaric"]
    command     = ["geolife_api.precompute.handlers.reader"]
  }

  environment {
    variables = {
      PREDICTIONS_TABLE      = aws_dynamodb_table.predictions.name
      SERVING_MODEL_VERSIONS = join(",", [for v in local.serving_model_versions : tostring(v)])
      DATA_VERSION           = "v_${var.data_version}"
      API_FUNCTION           = aws_lambda_alias.live.arn
      COMPUTE_TIMEOUT_S      = tostring(var.api_timeout - 2)
    }
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.reader.name
    application_log_level = "INFO"
    system_log_level      = "INFO"
  }

  depends_on = [aws_iam_role_policy.reader]
}

resource "aws_lambda_alias" "reader_live" {
  name             = "live"
  function_name    = aws_lambda_function.reader.function_name
  function_version = aws_lambda_function.reader.version
}

# Route cụ thể được API Gateway ưu tiên hơn $default: chỉ GET /v1/users/{userId}/prediction tới reader, mọi path
# khác vẫn tới function API.
resource "aws_apigatewayv2_integration" "reader" {
  api_id                 = aws_apigatewayv2_api.api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_alias.reader_live.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 30000
}

resource "aws_apigatewayv2_route" "reader" {
  api_id    = aws_apigatewayv2_api.api.id
  route_key = "GET /v1/users/{userId}/prediction"
  target    = "integrations/${aws_apigatewayv2_integration.reader.id}"
}

resource "aws_lambda_permission" "apigw_reader" {
  statement_id  = "apigw-invoke-reader"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reader.function_name
  qualifier     = aws_lambda_alias.reader_live.name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.api.execution_arn}/*"
}
