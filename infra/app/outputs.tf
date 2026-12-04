# invoke_url của stage $default kết thúc bằng "/"; bỏ đi để ghép được "$(url)/v1/..."
output "url" { value = trimsuffix(aws_apigatewayv2_stage.default.invoke_url, "/") }
output "image" { value = local.image }
output "function_name" { value = aws_lambda_function.api.function_name }
output "api_reserved_concurrency" { value = var.api_reserved_concurrency }

# Version vừa đóng từ $LATEST của từng function; make aws-promote đọc để ghi vào models.auto.tfvars.json.
output "published_versions" {
  value = { api = aws_lambda_function.api.version, worker = aws_lambda_function.worker.version }
}

output "live" {
  value = {
    lambda_version = aws_lambda_alias.live.function_version
    worker_version = aws_lambda_alias.worker_live.function_version
    model_version  = var.live.model_version
    canary_weight  = local.canary ? var.canary_weight : 0
  }
}

output "challenger" {
  value = {
    lambda_version = aws_lambda_alias.challenger.function_version
    worker_version = local.worker_challenger_version
    model_version  = var.challenger != null ? var.challenger.model_version : var.live.model_version
  }
}

# make aws-call-challenger ký request tới URL này bằng SigV4; kết thúc bằng "/" như invoke_url.
output "challenger_url" { value = trimsuffix(aws_lambda_function_url.challenger.function_url, "/") }

output "worker_function_name" { value = aws_lambda_function.worker.function_name }
output "jobs_table" { value = aws_dynamodb_table.jobs.name }
output "jobs_queue_url" { value = aws_sqs_queue.jobs.url }
output "jobs_dlq_url" { value = aws_sqs_queue.jobs_dlq.url }
# make aws-pause / aws-resume tắt / bật event source mapping theo UUID này.
output "jobs_mapping_uuid" { value = aws_lambda_event_source_mapping.jobs.uuid }

output "drift_function_name" { value = aws_lambda_function.drift.function_name }

output "predictions_table" { value = aws_dynamodb_table.predictions.name }
output "precompute_function_name" { value = aws_lambda_function.dispatch.function_name }
output "precompute_queue_url" { value = aws_sqs_queue.precompute.url }
output "precompute_dlq_url" { value = aws_sqs_queue.precompute_dlq.url }
output "precompute_mapping_uuid" { value = aws_lambda_event_source_mapping.precompute.uuid }
output "reader_function_name" { value = aws_lambda_function.reader.function_name }
output "reader_reserved_concurrency" { value = var.reader_reserved_concurrency }
output "serving_model_versions" { value = local.serving_model_versions }
