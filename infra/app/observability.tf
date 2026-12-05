# Cảnh báo và dashboard. Nguồn metric:
# - Có sẵn: API Gateway (AWS/ApiGateway), Lambda (AWS/Lambda), SQS (AWS/SQS).
# - Do app phát qua dòng log dự đoán theo EMF (src/geolife_api/monitoring/prediction_log.py): namespace Geolife, dimension
#   Function (api / worker) và ModelVersion (registry version).
# - Do job drift phát (drift.tf): DriftPSI theo ModelVersion.
# - Kết quả lưu sẵn (precompute.tf): không phát metric riêng; tỉ lệ đọc được và lần chạy tính sẵn đọc từ log bằng Logs
#   Insights (dòng event = "stored_lookup" của reader, event = "precompute" của worker).
# Mỗi alarm gửi email qua SNS cả khi chuyển sang ALARM lẫn khi trở lại OK.

resource "aws_sns_topic" "alerts" {
  name = "${local.name}-alerts"
}

# Email nhận cảnh báo phải bấm link xác nhận AWS gửi tới thì mới nhận được thông báo.
resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email != null ? 1 : 0
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

locals {
  api_gw_dims = { ApiId = aws_apigatewayv2_api.api.id, Stage = aws_apigatewayv2_stage.default.name }
  functions   = { api = aws_lambda_function.api.function_name, worker = aws_lambda_function.worker.function_name }
  # Function nhận request từ client (throttle là request bị từ chối) và mọi function có thể lỗi.
  throttled = merge(local.functions, { reader = aws_lambda_function.reader.function_name })
  erroring = merge(local.throttled, {
    drift    = aws_lambda_function.drift.function_name
    dispatch = aws_lambda_function.dispatch.function_name
  })
  alarm_to = [aws_sns_topic.alerts.arn]
}

# ---- Alarm ----
# Chu kỳ 60 giây để phát hiện sớm; "M trong N chu kỳ" để một phút lẻ tẻ không gây báo động.
# Không có request thì không có datapoint: coi là bình thường (notBreaching), vì API không có traffic nền.

# Latency phía client (gồm cả API Gateway), p95 trên mọi request.
resource "aws_cloudwatch_metric_alarm" "api_latency_p95" {
  alarm_name          = "${local.name}-api-latency-p95"
  alarm_description   = "p95 latency của HTTP API trên ${var.alarm_latency_p95_ms} ms ở 3 trong 5 phút gần nhất"
  namespace           = "AWS/ApiGateway"
  metric_name         = "Latency"
  dimensions          = local.api_gw_dims
  extended_statistic  = "p95"
  period              = 60
  evaluation_periods  = 5
  datapoints_to_alarm = 3
  threshold           = var.alarm_latency_p95_ms
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# Tỉ lệ 5xx trên tổng request; chỉ tính phút có từ 5 request trở lên để vài request lẻ không đẩy tỉ lệ lên cao.
resource "aws_cloudwatch_metric_alarm" "api_5xx_rate" {
  alarm_name          = "${local.name}-api-5xx-rate"
  alarm_description   = "Tỉ lệ 5xx của HTTP API trên ${var.alarm_5xx_rate_pct}% ở 2 trong 3 phút gần nhất"
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  threshold           = var.alarm_5xx_rate_pct
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to

  metric_query {
    id          = "rate"
    expression  = "IF(requests >= 5, 100 * errors / requests)"
    label       = "5xx (%)"
    return_data = true
  }
  metric_query {
    id = "errors"
    metric {
      namespace   = "AWS/ApiGateway"
      metric_name = "5xx"
      dimensions  = local.api_gw_dims
      stat        = "Sum"
      period      = 60
    }
  }
  metric_query {
    id = "requests"
    metric {
      namespace   = "AWS/ApiGateway"
      metric_name = "Count"
      dimensions  = local.api_gw_dims
      stat        = "Sum"
      period      = 60
    }
  }
}

# Lambda từ chối lần gọi vì hết concurrency (reserved concurrency, hoặc aws-pause đặt về 0).
resource "aws_cloudwatch_metric_alarm" "throttles" {
  for_each            = local.throttled
  alarm_name          = "${local.name}-${each.key}-throttles"
  alarm_description   = "Function ${each.value} bị throttle"
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  dimensions          = { FunctionName = each.value }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# Lần gọi kết thúc bằng lỗi của function (exception không bắt, timeout, hết RAM); lỗi theo contract (4xx, 503) không tính.
resource "aws_cloudwatch_metric_alarm" "errors" {
  for_each            = local.erroring
  alarm_name          = "${local.name}-${each.key}-errors"
  alarm_description   = "Function ${each.value} có lần gọi lỗi"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# Job nằm trong hàng đợi quá lâu: worker không theo kịp (maximum_concurrency) hoặc đang tạm dừng.
resource "aws_cloudwatch_metric_alarm" "jobs_age" {
  alarm_name          = "${local.name}-jobs-oldest-age"
  alarm_description   = "Message cũ nhất trong hàng đợi job đã chờ quá ${var.alarm_job_age_s} giây"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.jobs.name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = var.alarm_job_age_s
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# Có message trong DLQ: một job đã hết số lần thử; cần xem log của job đó.
resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = "${local.name}-jobs-dlq"
  alarm_description   = "DLQ của hàng đợi job có message"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.jobs_dlq.name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# Có message trong DLQ tính sẵn: một user đã hết số lần chạy; kết quả cũ của user (nếu có) giữ nguyên.
resource "aws_cloudwatch_metric_alarm" "precompute_dlq" {
  alarm_name          = "${local.name}-precompute-dlq"
  alarm_description   = "DLQ của hàng đợi tính sẵn có message"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.precompute_dlq.name }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_to
  ok_actions          = local.alarm_to
}

# ---- Dashboard ----
# Hàng 1 traffic và latency, hàng 2 lỗi và độ bão hoà, hàng 3 input / output của model, hàng 4 drift và alarm,
# hàng 5 kết quả lưu sẵn.
# Metric của app dùng SEARCH theo dimension ModelVersion, nên version mới (canary) tự hiện mà không sửa dashboard.

locals {
  region = var.region
  # metric của HTTP API: [namespace, tên metric, dimension...]
  apigw  = { ns = "AWS/ApiGateway", dims = ["ApiId", aws_apigatewayv2_api.api.id, "Stage", aws_apigatewayv2_stage.default.name] }
  search = { for f in ["api", "worker"] : f => "{Geolife,Function,ModelVersion} Function=\"${f}\"" }

  widgets = [
    # Hàng 1
    {
      type = "metric", x = 0, y = 0, width = 8, height = 6
      properties = {
        title = "Request và mã lỗi (HTTP API)", region = local.region, view = "timeSeries", stat = "Sum", period = 60
        metrics = [
          concat([local.apigw.ns, "Count"], local.apigw.dims, [{ label = "request" }]),
          [".", "4xx", ".", ".", ".", ".", { label = "4xx" }],
          [".", "5xx", ".", ".", ".", ".", { label = "5xx", color = "#d62728" }],
        ]
      }
    },
    {
      type = "metric", x = 8, y = 0, width = 8, height = 6
      properties = {
        title = "Latency HTTP API (ms)", region = local.region, view = "timeSeries", period = 60
        metrics = [
          concat([local.apigw.ns, "Latency"], local.apigw.dims, [{ stat = "p50", label = "p50" }]),
          [".", ".", ".", ".", ".", ".", { stat = "p95", label = "p95" }],
          [".", ".", ".", ".", ".", ".", { stat = "p99", label = "p99" }],
        ]
        annotations = { horizontal = [{ value = var.alarm_latency_p95_ms, label = "ngưỡng alarm p95" }] }
      }
    },
    {
      type = "metric", x = 16, y = 0, width = 8, height = 6
      properties = {
        title = "Thời gian dự đoán p95 theo model version (ms)", region = local.region, view = "timeSeries"
        metrics = [
          [{ expression = "SEARCH('${local.search.api} MetricName=\"RequestMs\"', 'p95', 60)", label = "sync", id = "s" }],
          [{ expression = "SEARCH('${local.search.worker} MetricName=\"RequestMs\"', 'p95', 60)", label = "job", id = "j" }],
        ]
      }
    },
    # Hàng 2
    {
      type = "metric", x = 0, y = 6, width = 8, height = 6
      properties = {
        title = "Concurrency và throttle", region = local.region, view = "timeSeries", period = 60
        metrics = [
          ["AWS/Lambda", "ConcurrentExecutions", "FunctionName", local.functions.api, { stat = "Maximum", label = "api concurrency" }],
          ["...", local.functions.worker, { stat = "Maximum", label = "worker concurrency" }],
          [".", "Throttles", ".", local.functions.api, { stat = "Sum", label = "api throttle", color = "#d62728" }],
          ["...", local.functions.worker, { stat = "Sum", label = "worker throttle", color = "#ff7f0e" }],
        ]
      }
    },
    {
      type = "metric", x = 8, y = 6, width = 8, height = 6
      properties = {
        title = "Lỗi function và cold start", region = local.region, view = "timeSeries", period = 60, stat = "Sum"
        metrics = [
          ["AWS/Lambda", "Errors", "FunctionName", local.functions.api, { label = "api lỗi", color = "#d62728" }],
          ["...", local.functions.worker, { label = "worker lỗi", color = "#ff7f0e" }],
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"ColdStart\"', 'Sum', 60)", label = "cold start", id = "c" }],
        ]
      }
    },
    {
      type = "metric", x = 16, y = 6, width = 8, height = 6
      properties = {
        title = "Hàng đợi job", region = local.region, view = "timeSeries", period = 60, stat = "Maximum"
        metrics = [
          ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.jobs.name, { label = "đang chờ" }],
          [".", "ApproximateNumberOfMessagesNotVisible", ".", ".", { label = "đang xử lý" }],
          [".", "ApproximateNumberOfMessagesVisible", ".", aws_sqs_queue.jobs_dlq.name, { label = "DLQ", color = "#d62728" }],
          [".", "ApproximateAgeOfOldestMessage", ".", aws_sqs_queue.jobs.name, { label = "tuổi message cũ nhất (s)", yAxis = "right" }],
        ]
      }
    },
    # Hàng 3
    {
      type = "metric", x = 0, y = 12, width = 8, height = 6
      properties = {
        title = "Số điểm mỗi dự đoán (p50, p95)", region = local.region, view = "timeSeries"
        metrics = [
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"NPoints\"', 'p50', 60)", label = "p50", id = "p50" }],
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"NPoints\"', 'p95', 60)", label = "p95", id = "p95" }],
        ]
      }
    },
    {
      type = "metric", x = 8, y = 12, width = 8, height = 6
      properties = {
        title = "Tỉ lệ abstain theo model version", region = local.region, view = "timeSeries"
        yAxis = { left = { min = 0, max = 1 } }
        metrics = [
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"HomeAbstain\"', 'Average', 60)", label = "home", id = "h" }],
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"OfficeAbstain\"', 'Average', 60)", label = "office", id = "o" }],
        ]
      }
    },
    {
      type = "metric", x = 16, y = 12, width = 8, height = 6
      properties = {
        title = "Confidence trung vị theo model version", region = local.region, view = "timeSeries"
        yAxis = { left = { min = 0, max = 1 } }
        metrics = [
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"HomeConfidence\"', 'p50', 60)", label = "home", id = "h" }],
          [{ expression = "SEARCH('{Geolife,Function,ModelVersion} MetricName=\"OfficeConfidence\"', 'p50', 60)", label = "office", id = "o" }],
        ]
      }
    },
    # Hàng 4
    {
      type = "metric", x = 0, y = 18, width = 8, height = 6
      properties = {
        title = "Drift: PSI lớn nhất theo model version", region = local.region, view = "timeSeries"
        metrics = [
          [{ expression = "SEARCH('{Geolife,ModelVersion} MetricName=\"DriftPSI\"', 'Maximum', ${var.drift_rate_minutes * 60})", label = "PSI", id = "d" }],
        ]
        annotations = { horizontal = [{ value = var.drift_psi_threshold, label = "ngưỡng alarm" }] }
      }
    },
    {
      type = "log", x = 8, y = 18, width = 8, height = 6
      properties = {
        title = "Drift: PSI theo trường, các lần chạy gần nhất", region = local.region, view = "table"
        query = join(" | ", [
          "SOURCE '${aws_cloudwatch_log_group.drift.name}'",
          "filter event = \"drift\"",
          "fields @timestamp, ModelVersion, status, n, DriftPSI, psi.inputNPoints, psi.inputMedianDtS, psi.inputNightFrac, psi.HomeAbstain, psi.OfficeAbstain",
          "sort @timestamp desc",
          "limit 20",
        ])
      }
    },
    {
      type = "alarm", x = 16, y = 18, width = 8, height = 6
      properties = {
        title = "Alarm"
        alarms = concat(
          [aws_cloudwatch_metric_alarm.api_latency_p95.arn, aws_cloudwatch_metric_alarm.api_5xx_rate.arn,
            aws_cloudwatch_metric_alarm.jobs_age.arn, aws_cloudwatch_metric_alarm.dlq.arn,
          aws_cloudwatch_metric_alarm.drift.arn, aws_cloudwatch_metric_alarm.precompute_dlq.arn],
          [for a in aws_cloudwatch_metric_alarm.throttles : a.arn],
          [for a in aws_cloudwatch_metric_alarm.errors : a.arn],
        )
      }
    },
    # Hàng 5
    {
      type = "log", x = 0, y = 24, width = 8, height = 6
      properties = {
        title = "Đọc kết quả lưu sẵn: số lần theo kết quả (5 phút)", region = local.region, view = "bar"
        query = join(" | ", [
          "SOURCE '${aws_cloudwatch_log_group.reader.name}'",
          "filter event = \"stored_lookup\"",
          "stats count(*) by outcome, bin(5m)",
        ])
      }
    },
    {
      type = "metric", x = 8, y = 24, width = 8, height = 6
      properties = {
        title = "Reader: thời gian chạy (ms, gồm chờ function API khi bảng trượt) và số lần gọi", region = local.region, view = "timeSeries", period = 60
        metrics = [
          ["AWS/Lambda", "Duration", "FunctionName", aws_lambda_function.reader.function_name, { stat = "p50", label = "p50" }],
          ["...", { stat = "p95", label = "p95" }],
          [".", "Invocations", ".", ".", { stat = "Sum", label = "lần gọi", yAxis = "right" }],
        ]
      }
    },
    {
      type = "metric", x = 16, y = 24, width = 8, height = 6
      properties = {
        title = "Hàng đợi tính sẵn", region = local.region, view = "timeSeries", period = 60, stat = "Maximum"
        metrics = [
          ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.precompute.name, { label = "đang chờ" }],
          [".", "ApproximateNumberOfMessagesNotVisible", ".", ".", { label = "đang xử lý" }],
          [".", "ApproximateNumberOfMessagesVisible", ".", aws_sqs_queue.precompute_dlq.name, { label = "DLQ", color = "#d62728" }],
        ]
      }
    },
  ]
}

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = local.name
  dashboard_body = jsonencode({ widgets = local.widgets })
}
