# ============================================================================
# perf_mon log group -> subscription filter -> Firehose (+ processor lambda) -> S3
# Same account now, so no cross-account CWL destination like BFD had
# ============================================================================

resource "aws_cloudwatch_log_group" "firehose" {
  name              = "/aws/kinesisfirehose/${local.env_prefix}-perf-mon"
  retention_in_days = 30
  kms_key_id        = local.kms_key_arn
}

resource "aws_cloudwatch_log_stream" "firehose" {
  name           = "S3Delivery"
  log_group_name = aws_cloudwatch_log_group.firehose.name
}

data "aws_iam_policy_document" "firehose_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["firehose.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "sts:ExternalId"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "firehose" {
  name                 = "${local.env_prefix}-firehose"
  path                 = local.iam_path
  assume_role_policy   = data.aws_iam_policy_document.firehose_assume_role.json
  permissions_boundary = local.permissions_boundary
}

data "aws_iam_policy_document" "firehose" {
  statement {
    sid = "WriteToBucket"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetBucketLocation",
      "s3:GetObject",
      "s3:ListBucket",
      "s3:ListBucketMultipartUploads",
      "s3:PutObject",
    ]
    resources = [
      local.bucket_arn,
      "${local.bucket_arn}/${local.raw_prefix}/*",
      "${local.bucket_arn}/databases/${local.database}/events_errors/*",
    ]
  }
  statement {
    sid       = "Encrypt"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [local.kms_key_arn]
  }
  statement {
    sid       = "InvokeProcessor"
    actions   = ["lambda:InvokeFunction", "lambda:GetFunctionConfiguration"]
    resources = [local.processor_arn, "${local.processor_arn}:*"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.firehose.arn}:*"]
  }
}

resource "aws_iam_role_policy" "firehose" {
  name   = "${local.env_prefix}-firehose"
  role   = aws_iam_role.firehose.id
  policy = data.aws_iam_policy_document.firehose.json
}

resource "aws_kinesis_firehose_delivery_stream" "perf_mon" {
  name        = "${local.env_prefix}-perf-mon"
  destination = "extended_s3"

  extended_s3_configuration {
    bucket_arn         = local.bucket_arn
    role_arn           = aws_iam_role.firehose.arn
    kms_key_arn        = local.kms_key_arn
    buffering_interval = var.firehose_buffer_interval
    buffering_size     = var.firehose_buffer_size
    compression_format = "GZIP"

    # Use lowercase yyyy (calendar year) intentionally; BFD's YYYY (week year) pushed late-Dec logs into the next year.
    prefix              = "${local.raw_prefix}/dt=!{timestamp:yyyy/MM/dd/HH}/"
    error_output_prefix = "databases/${local.database}/events_errors/${local.table_env}/!{firehose:error-output-type}/!{timestamp:yyyy-MM-dd}/"

    # Processor Lambda unpacks the gzipped CloudWatch Logs envelope itself, so keep native decompression disabled.
    processing_configuration {
      enabled = true
      processors {
        type = "Lambda"
        parameters {
          parameter_name  = "LambdaArn"
          parameter_value = "${local.processor_arn}:$LATEST"
        }
      }
    }

    cloudwatch_logging_options {
      enabled         = true
      log_group_name  = aws_cloudwatch_log_group.firehose.name
      log_stream_name = aws_cloudwatch_log_stream.firehose.name
    }
  }

  server_side_encryption {
    enabled  = true
    key_type = "AWS_OWNED_CMK"
  }

  depends_on = [aws_lambda_function.processor, aws_iam_role_policy.firehose]
}

# ----------------------------------------------------------------------------
# Subscription filter on the app's perf_mon log group
# ----------------------------------------------------------------------------

data "aws_iam_policy_document" "cwl_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["logs.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:logs:${local.region}:${local.account_id}:*"]
    }
  }
}

resource "aws_iam_role" "cwl_to_firehose" {
  name                 = "${local.env_prefix}-cwl-to-firehose"
  path                 = local.iam_path
  assume_role_policy   = data.aws_iam_policy_document.cwl_assume_role.json
  permissions_boundary = local.permissions_boundary
}

data "aws_iam_policy_document" "cwl_to_firehose" {
  statement {
    actions   = ["firehose:PutRecord", "firehose:PutRecordBatch"]
    resources = [aws_kinesis_firehose_delivery_stream.perf_mon.arn]
  }
}

resource "aws_iam_role_policy" "cwl_to_firehose" {
  name   = "${local.env_prefix}-cwl-to-firehose"
  role   = aws_iam_role.cwl_to_firehose.id
  policy = data.aws_iam_policy_document.cwl_to_firehose.json
}

# A log group supports at most 2 subscription filters. Verify a slot is free before adding an env to var.subscribe_envs.
resource "aws_cloudwatch_log_subscription_filter" "perf_mon" {
  count           = local.subscribe ? 1 : 0
  name            = "${local.env_prefix}-perf-mon"
  log_group_name  = local.perf_mon_log_group
  filter_pattern  = ""
  destination_arn = aws_kinesis_firehose_delivery_stream.perf_mon.arn
  role_arn        = aws_iam_role.cwl_to_firehose.arn
}

# ----------------------------------------------------------------------------
# Alarm when the feed goes quiet
# ----------------------------------------------------------------------------

# Catch silent feed outages quickly: if the subscription filter is removed or displaced, nothing errors
# and Firehose simply stops receiving records, resulting in an empty/partial weekly build.
# Treat missing data as breaching because a stopped feed emits zero datapoints.
resource "aws_cloudwatch_metric_alarm" "firehose_no_records" {
  count               = local.subscribe && contains(var.incoming_records_alarm_envs, local.env) ? 1 : 0
  alarm_name          = "${local.env_prefix}-perf-mon-no-records"
  alarm_description   = "No perf_mon records into ${aws_kinesis_firehose_delivery_stream.perf_mon.name} for ${var.incoming_records_alarm_hours}h. Check the subscription filter on ${local.perf_mon_log_group} is still there"
  namespace           = "AWS/Firehose"
  metric_name         = "IncomingRecords"
  dimensions          = { DeliveryStreamName = aws_kinesis_firehose_delivery_stream.perf_mon.name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = var.incoming_records_alarm_hours
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [data.aws_sns_topic.alarms.arn]
  ok_actions          = [data.aws_sns_topic.alarms.arn]
}
