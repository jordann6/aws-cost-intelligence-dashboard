# Landing zone mode: the dashboard runs inside the finops account, reads the org
# CUR through Athena, and keeps the standalone Cost Explorer mode untouched
# (terraform/ at the repo root). The analyzer and API Lambdas are the same source
# files; only the ingester differs.

locals {
  tags = { Component = "cost-dashboard" }
}

# ---- Data ----------------------------------------------------------------------

resource "aws_dynamodb_table" "dashboard" {
  #checkov:skip=CKV_AWS_119:Derived, rebuildable cost aggregates; the AWS-owned key is enough.
  name         = local.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_sns_topic" "alerts" {
  #checkov:skip=CKV_AWS_26:Cost alerts carry service names and totals only; the AWS-managed key is enough.
  name = "${local.name}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email != "" ? 1 : 0
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# ---- IAM -----------------------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_kms_alias" "athena" {
  name = "alias/lz-finops-athena"
}

locals {
  workgroup_arn = "arn:aws:athena:${var.region}:${local.account_id}:workgroup/${var.athena_workgroup}"
  glue_arns = [
    "arn:aws:glue:${var.region}:${local.account_id}:catalog",
    "arn:aws:glue:${var.region}:${local.account_id}:database/${var.glue_database}",
    "arn:aws:glue:${var.region}:${local.account_id}:table/${var.glue_database}/${var.cur_table}",
  ]
  roles = ["ingester", "analyzer", "api"]
}

resource "aws_iam_role" "fn" {
  for_each             = toset(local.roles)
  name                 = "${local.name}-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.lambda_assume.json
  permissions_boundary = var.runtime_boundary_arn
}

resource "aws_iam_role_policy_attachment" "basic" {
  for_each   = aws_iam_role.fn
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "ingester" {
  statement {
    sid       = "RunQueriesInTheFinopsWorkgroup"
    actions   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution", "athena:GetWorkGroup"]
    resources = [local.workgroup_arn]
  }
  statement {
    sid       = "ReadTheCurTable"
    actions   = ["glue:GetTable", "glue:GetDatabase", "glue:GetPartitions"]
    resources = local.glue_arns
  }
  statement {
    sid       = "ReadCurFiles"
    actions   = ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"]
    resources = ["arn:aws:s3:::${var.cur_bucket}", "arn:aws:s3:::${var.cur_bucket}/*"]
  }
  statement {
    sid       = "WriteQueryResults"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation", "s3:AbortMultipartUpload"]
    resources = ["arn:aws:s3:::${var.athena_results_bucket}", "arn:aws:s3:::${var.athena_results_bucket}/*"]
  }
  statement {
    sid       = "ResultsKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [data.aws_kms_alias.athena.target_key_arn]
  }
  statement {
    sid       = "TagComplianceReport"
    actions   = ["s3:PutObject"]
    resources = ["arn:aws:s3:::${var.cur_bucket}/reports/*"]
  }
  statement {
    sid       = "WriteAggregates"
    actions   = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"]
    resources = [aws_dynamodb_table.dashboard.arn]
  }
}

data "aws_iam_policy_document" "analyzer" {
  statement {
    actions   = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:BatchWriteItem"]
    resources = [aws_dynamodb_table.dashboard.arn]
  }
  statement {
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }
}

data "aws_iam_policy_document" "api" {
  statement {
    actions   = ["dynamodb:Query"]
    resources = [aws_dynamodb_table.dashboard.arn]
  }
}

resource "aws_iam_role_policy" "fn" {
  for_each = {
    ingester = data.aws_iam_policy_document.ingester.json
    analyzer = data.aws_iam_policy_document.analyzer.json
    api      = data.aws_iam_policy_document.api.json
  }
  name   = "${each.key}-policy"
  role   = aws_iam_role.fn[each.key].id
  policy = each.value
}

# ---- Functions -----------------------------------------------------------------

data "archive_file" "fn" {
  for_each    = { ingester = "athena_ingester", analyzer = "analyzer", api = "api" }
  type        = "zip"
  source_file = "${path.module}/../../lambda/${each.value}.py"
  output_path = "${path.module}/${each.key}.zip"
}

resource "aws_lambda_function" "ingester" {
  #checkov:skip=CKV_AWS_115:Reserved concurrency is opt-in through var.reserved_concurrency. A new account's Lambda limit is 10 and Lambda keeps 10 unreserved, so no function can reserve any until the limit is raised.
  #checkov:skip=CKV_AWS_117:No VPC; the function only calls AWS APIs and holds no private data path.
  #checkov:skip=CKV_AWS_116:Scheduled invoke; a DLQ would only hold an EventBridge payload with no data.
  #checkov:skip=CKV_AWS_173:Environment values are names and ARNs, not secrets.
  #checkov:skip=CKV_AWS_272:Code signing is not used for this repo's functions.
  #checkov:skip=CKV_AWS_50:X-Ray adds cost with no use at one daily invocation.
  function_name                  = "${local.name}-ingester"
  role                           = aws_iam_role.fn["ingester"].arn
  handler                        = "athena_ingester.handler"
  runtime                        = "python3.12"
  timeout                        = 600
  memory_size                    = 256
  reserved_concurrent_executions = lookup(var.reserved_concurrency, "ingester", -1)
  filename                       = data.archive_file.fn["ingester"].output_path
  source_code_hash               = data.archive_file.fn["ingester"].output_base64sha256

  environment {
    variables = {
      TABLE_NAME       = aws_dynamodb_table.dashboard.name
      ATHENA_WORKGROUP = var.athena_workgroup
      GLUE_DATABASE    = var.glue_database
      CUR_TABLE        = var.cur_table
      WORKLOAD_TAG     = var.workload_tag
      REQUIRED_TAGS    = jsonencode(var.required_tags)
      REPORT_BUCKET    = var.cur_bucket
    }
  }
}

resource "aws_lambda_function" "analyzer" {
  #checkov:skip=CKV_AWS_115:Reserved concurrency is opt-in through var.reserved_concurrency. A new account's Lambda limit is 10 and Lambda keeps 10 unreserved, so no function can reserve any until the limit is raised.
  #checkov:skip=CKV_AWS_117:No VPC; the function only calls AWS APIs and holds no private data path.
  #checkov:skip=CKV_AWS_116:Scheduled invoke; a DLQ would only hold an EventBridge payload with no data.
  #checkov:skip=CKV_AWS_173:Environment values are names and ARNs, not secrets.
  #checkov:skip=CKV_AWS_272:Code signing is not used for this repo's functions.
  #checkov:skip=CKV_AWS_50:X-Ray adds cost with no use at one daily invocation.
  function_name                  = "${local.name}-analyzer"
  role                           = aws_iam_role.fn["analyzer"].arn
  handler                        = "analyzer.handler"
  runtime                        = "python3.12"
  timeout                        = 300
  reserved_concurrent_executions = lookup(var.reserved_concurrency, "analyzer", -1)
  filename                       = data.archive_file.fn["analyzer"].output_path
  source_code_hash               = data.archive_file.fn["analyzer"].output_base64sha256

  environment {
    variables = {
      TABLE_NAME      = aws_dynamodb_table.dashboard.name
      ALERT_TOPIC_ARN = aws_sns_topic.alerts.arn
      MIN_ANOMALY_USD = tostring(var.min_anomaly_usd)
    }
  }
}

resource "aws_lambda_function" "api" {
  #checkov:skip=CKV_AWS_115:Reserved concurrency is opt-in through var.reserved_concurrency. A new account's Lambda limit is 10 and Lambda keeps 10 unreserved, so no function can reserve any until the limit is raised.
  #checkov:skip=CKV_AWS_117:No VPC; the function only reads one DynamoDB table.
  #checkov:skip=CKV_AWS_116:Synchronous API handler; a DLQ does not apply.
  #checkov:skip=CKV_AWS_173:Environment values are names, not secrets.
  #checkov:skip=CKV_AWS_272:Code signing is not used for this repo's functions.
  #checkov:skip=CKV_AWS_50:X-Ray adds cost with no use at this volume.
  function_name                  = "${local.name}-api"
  role                           = aws_iam_role.fn["api"].arn
  handler                        = "api.handler"
  runtime                        = "python3.12"
  timeout                        = 30
  reserved_concurrent_executions = lookup(var.reserved_concurrency, "api", -1)
  filename                       = data.archive_file.fn["api"].output_path
  source_code_hash               = data.archive_file.fn["api"].output_base64sha256

  environment {
    variables = {
      TABLE_NAME = aws_dynamodb_table.dashboard.name
    }
  }
}

resource "aws_cloudwatch_log_group" "fn" {
  #checkov:skip=CKV_AWS_158:Function logs hold no data beyond counts and query ids; the default service key is enough.
  for_each          = { ingester = aws_lambda_function.ingester.function_name, analyzer = aws_lambda_function.analyzer.function_name, api = aws_lambda_function.api.function_name }
  name              = "/aws/lambda/${each.value}"
  retention_in_days = 365
}

# ---- Schedule ------------------------------------------------------------------
# The CUR is delivered up to three times a day, so ingest after the usual window
# and analyze an hour later.

resource "aws_scheduler_schedule_group" "dashboard" {
  name = local.name
}

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name                 = "${local.name}-scheduler"
  assume_role_policy   = data.aws_iam_policy_document.scheduler_assume.json
  permissions_boundary = var.runtime_boundary_arn
}

resource "aws_iam_role_policy" "scheduler" {
  name = "invoke-ingest-and-analyze"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = [aws_lambda_function.ingester.arn, aws_lambda_function.analyzer.arn]
    }]
  })
}

resource "aws_scheduler_schedule" "ingest" {
  name                         = "daily-ingest"
  group_name                   = aws_scheduler_schedule_group.dashboard.name
  schedule_expression          = "cron(0 7 * * ? *)"
  schedule_expression_timezone = "UTC"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_function.ingester.arn
    role_arn = aws_iam_role.scheduler.arn
  }
}

resource "aws_scheduler_schedule" "analyze" {
  name                         = "daily-analyze"
  group_name                   = aws_scheduler_schedule_group.dashboard.name
  schedule_expression          = "cron(0 8 * * ? *)"
  schedule_expression_timezone = "UTC"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_function.analyzer.arn
    role_arn = aws_iam_role.scheduler.arn
  }
}

# ---- API -----------------------------------------------------------------------

resource "aws_apigatewayv2_api" "dashboard" {
  name          = local.name
  protocol_type = "HTTP"

  cors_configuration {
    allow_origins = [var.frontend_origin]
    allow_methods = ["GET", "OPTIONS"]
    allow_headers = ["Content-Type"]
  }
}

resource "aws_cloudwatch_log_group" "api" {
  #checkov:skip=CKV_AWS_158:Access logs hold request paths only; the default service key is enough.
  name              = "/aws/apigateway/${local.name}"
  retention_in_days = 365
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.dashboard.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = 20
    throttling_rate_limit  = 10
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api.arn
    format = jsonencode({
      requestId = "$context.requestId", ip = "$context.identity.sourceIp",
      route     = "$context.routeKey", status = "$context.status", latency = "$context.responseLatency"
    })
  }
}

resource "aws_apigatewayv2_integration" "api" {
  api_id                 = aws_apigatewayv2_api.dashboard.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api.invoke_arn
  payload_format_version = "2.0"
}

locals {
  routes = [
    "costs", "anomalies", "forecast", "tags", "costs-by-tag", "focus",
    "costs-by-account", "costs-by-cost-center", "data-transfer", "untagged",
  ]
}

# Every route requires a SigV4-signed request (AWS_IAM). The API returns org spend
# by account, cost center and tag, so it is never anonymous. A caller needs
# execute-api:Invoke on this API, so access is granted per IAM principal and a
# frontend later signs through Cognito or a signing proxy rather than the API
# going public.
resource "aws_apigatewayv2_route" "r" {
  for_each           = toset(local.routes)
  api_id             = aws_apigatewayv2_api.dashboard.id
  route_key          = "GET /${each.key}"
  target             = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type = "AWS_IAM"
}

resource "aws_lambda_permission" "api_gateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.dashboard.execution_arn}/*/*"
}
