# ============================================================================
# Lambdas (shared per account)
#   firehose processor: unpacks CWL envelopes into one json line per log event
#   weekly tables:      runs the global_state SQL via athena and (optionally) ships csvs to CDAP
# Code is ported as-is from beneficiary-fhir-data insights/terraform/projects/bb2
# ============================================================================

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ----------------------------------------------------------------------------
# Firehose processor
# ----------------------------------------------------------------------------

data "archive_file" "processor" {
  type        = "zip"
  source_file = "${path.module}/lambda/firehose_processor/lambda_function.py"
  output_path = "${path.module}/.build/firehose_processor.zip"
}

resource "aws_cloudwatch_log_group" "processor" {
  count             = local.create_shared ? 1 : 0
  name              = "/aws/lambda/${local.processor_name}"
  retention_in_days = 30
  kms_key_id        = local.kms_key_arn

  depends_on = [aws_kms_key.insights]
}

resource "aws_iam_role" "processor" {
  count                = local.create_shared ? 1 : 0
  name                 = local.processor_name
  path                 = local.iam_path
  assume_role_policy   = data.aws_iam_policy_document.lambda_assume_role.json
  permissions_boundary = local.permissions_boundary
}

data "aws_iam_policy_document" "processor" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${local.processor_name}:*"]
  }
  # Re-ingest records that exceed Firehose's 6 MB Lambda transformation response limit.
  statement {
    sid       = "Reingest"
    actions   = ["firehose:PutRecordBatch"]
    resources = ["arn:aws:firehose:${local.region}:${local.account_id}:deliverystream/bb-*-insights-perf-mon"]
  }
}

resource "aws_iam_role_policy" "processor" {
  count  = local.create_shared ? 1 : 0
  name   = local.processor_name
  role   = aws_iam_role.processor[0].id
  policy = data.aws_iam_policy_document.processor.json
}

resource "aws_lambda_function" "processor" {
  count            = local.create_shared ? 1 : 0
  function_name    = local.processor_name
  description      = "Extracts individual log events from CloudWatch Logs records sent to the perf_mon Firehose"
  role             = aws_iam_role.processor[0].arn
  handler          = "lambda_function.lambda_handler"
  runtime          = "python3.14"
  memory_size      = 128
  timeout          = 60
  filename         = data.archive_file.processor.output_path
  source_code_hash = data.archive_file.processor.output_base64sha256

  depends_on = [aws_cloudwatch_log_group.processor]
}

# ----------------------------------------------------------------------------
# Weekly global_state tables
# ----------------------------------------------------------------------------

# Include only Python modules and SQL templates in the zip to avoid packaging stray local files.
data "archive_file" "weekly" {
  type        = "zip"
  output_path = "${path.module}/.build/weekly_tables.zip"

  dynamic "source" {
    for_each = fileset("${path.module}/lambda/weekly_tables", "{*.py,utils/*.py,sql_templates/*.sql}")
    content {
      filename = source.value
      content  = file("${path.module}/lambda/weekly_tables/${source.value}")
    }
  }
}

resource "aws_cloudwatch_log_group" "weekly" {
  count             = local.create_shared ? 1 : 0
  name              = "/aws/lambda/${local.weekly_name}"
  retention_in_days = 90
  kms_key_id        = local.kms_key_arn

  depends_on = [aws_kms_key.insights]
}

resource "aws_iam_role" "weekly" {
  count                = local.create_shared ? 1 : 0
  name                 = local.weekly_name
  path                 = local.iam_path
  assume_role_policy   = data.aws_iam_policy_document.lambda_assume_role.json
  permissions_boundary = local.permissions_boundary
}

data "aws_iam_policy_document" "weekly" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${local.weekly_name}:*"]
  }
  statement {
    sid = "Athena"
    actions = [
      "athena:GetQueryExecution",
      "athena:GetQueryResults",
      "athena:GetWorkGroup",
      "athena:StartQueryExecution",
      "athena:StopQueryExecution",
    ]
    resources = ["arn:aws:athena:${local.region}:${local.account_id}:workgroup/${local.workgroup}"]
  }
  statement {
    sid = "Glue"
    actions = [
      "glue:BatchCreatePartition",
      "glue:CreateTable",
      "glue:DeleteTable",
      "glue:BatchGetPartition",
      "glue:GetDatabase",
      "glue:GetDatabases",
      "glue:GetPartition",
      "glue:GetPartitions",
      "glue:GetTable",
      "glue:GetTables",
      "glue:UpdateTable",
    ]
    resources = [
      "arn:aws:glue:${local.region}:${local.account_id}:catalog",
      "arn:aws:glue:${local.region}:${local.account_id}:database/${local.database}",
      "arn:aws:glue:${local.region}:${local.account_id}:table/${local.database}/*",
    ]
  }
  statement {
    sid = "Bucket"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetBucketLocation",
      "s3:GetObject",
      "s3:ListBucket",
      "s3:ListMultipartUploadParts",
      "s3:PutObject",
    ]
    resources = [local.bucket_arn, "${local.bucket_arn}/*"]
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [local.kms_key_arn]
  }

  dynamic "statement" {
    for_each = local.cdap_export_bucket != "" ? [1] : []
    content {
      sid       = "CdapExport"
      actions   = ["s3:PutObject"]
      resources = ["arn:aws:s3:::${local.cdap_export_bucket}/latest_*.csv"]
    }
  }
  dynamic "statement" {
    for_each = local.cdap_export_kms_key != "" ? [1] : []
    content {
      sid       = "CdapExportKms"
      actions   = ["kms:GenerateDataKey"]
      resources = [local.cdap_export_kms_key]
    }
  }
}

resource "aws_iam_role_policy" "weekly" {
  count  = local.create_shared ? 1 : 0
  name   = local.weekly_name
  role   = aws_iam_role.weekly[0].id
  policy = data.aws_iam_policy_document.weekly.json
}

resource "aws_lambda_function" "weekly" {
  count         = local.create_shared ? 1 : 0
  function_name = local.weekly_name
  description   = "Builds the weekly global_state tables via Athena for QuickSight + the CDAP csv export"
  role          = aws_iam_role.weekly[0].arn
  handler       = "lambda_function.lambda_handler"
  runtime       = "python3.14"
  # 128 MB was too small once CSV exports grew to full history.
  memory_size = 1024
  timeout     = 900
  # Run one invocation at a time. Sandbox and prod share this function, so any overlap
  # waits in the async queue instead of running concurrently.
  reserved_concurrent_executions = 1
  filename                       = data.archive_file.weekly.output_path
  source_code_hash               = data.archive_file.weekly.output_base64sha256

  # Managed in OpenTofu (previously set manually in the console in BFD).
  environment {
    variables = {
      BCDA_BUCKET_NAME = local.cdap_export_bucket
      KMS_KEY          = local.cdap_export_kms_key
    }
  }

  depends_on = [aws_cloudwatch_log_group.weekly]
}

# Disable async retries: retrying after a partial run can insert duplicate weekly rows and export them to CDAP.
resource "aws_lambda_function_event_invoke_config" "weekly" {
  count                  = local.create_shared ? 1 : 0
  function_name          = aws_lambda_function.weekly[0].function_name
  maximum_retry_attempts = 0
}

# ----------------------------------------------------------------------------
# Weekly schedule (per env)
# ----------------------------------------------------------------------------

resource "aws_cloudwatch_event_rule" "weekly" {
  name                = "${local.env_prefix}-weekly-tables"
  description         = "Weekly global_state table build for ${local.table_env}"
  schedule_expression = var.weekly_schedules[local.env]
  # Disabled for envs not in var.schedule_envs so idle pipelines do not trigger weekly alerts.
  state = local.scheduled ? "ENABLED" : "DISABLED"
}

resource "aws_cloudwatch_event_target" "weekly" {
  rule = aws_cloudwatch_event_rule.weekly.name
  arn  = local.weekly_lambda_arn

  # IS_LOCAL skips the CDAP CSV export. Only envs in var.cdap_export_envs export, and each env
  # writes only its own tables (var.cdap_export_tables) so sandbox cannot overwrite prod CSVs.
  input = jsonencode({
    REGION           = local.region
    WORKGROUP        = local.workgroup
    DATABASE         = local.database
    ENV              = local.table_env
    BASENAME_MAIN    = "global_state"
    BASENAME_PER_APP = "global_state_per_app"
    TARGET_DATE      = ""
    # Sleep duration between Athena retries (code default is 300s, which consumes too much of the 15-min timeout).
    RETRY_SLEEP_SECONDS = "60"
    IS_LOCAL            = !local.cdap_export
    EXPORT_TABLES       = lookup(var.cdap_export_tables, local.env, [])
  })

  depends_on = [aws_lambda_function.weekly]

  lifecycle {
    precondition {
      condition     = !local.cdap_export || (local.cdap_export_bucket != "" && local.cdap_export_kms_key != "")
      error_message = "cdap_export_envs has ${local.env} but SSM ${local.cdap_ssm_path}/{bucket,kms_key_arn} isn't set."
    }
    precondition {
      condition     = !local.cdap_export || length(lookup(var.cdap_export_tables, local.env, [])) > 0
      error_message = "cdap_export_envs has ${local.env} but cdap_export_tables has nothing for it."
    }
  }
}

resource "aws_lambda_permission" "weekly" {
  statement_id  = "AllowEventBridge-${local.env}"
  action        = "lambda:InvokeFunction"
  function_name = local.weekly_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.weekly.arn

  depends_on = [aws_lambda_function.weekly]
}

# ----------------------------------------------------------------------------
# Alarm on failed weekly runs
# ----------------------------------------------------------------------------

# Since async retries are disabled, a failed or timed-out run leaves a missed week until rerun manually
# with TARGET_DATE. One shared Lambda serves both prod and sandbox, so this alarm covers both.
data "aws_sns_topic" "alarms" {
  name = "bb-${local.env}-api-cloudwatch-alarms"
}

resource "aws_cloudwatch_metric_alarm" "weekly_errors" {
  count               = local.create_shared ? 1 : 0
  alarm_name          = "${local.weekly_name}-errors"
  alarm_description   = "Weekly global_state table build failed. Rerun with TARGET_DATE set to the missed report week"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.weekly_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [data.aws_sns_topic.alarms.arn]

  depends_on = [aws_lambda_function.weekly]
}
