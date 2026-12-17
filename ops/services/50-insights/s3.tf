# ============================================================================
# KMS + S3 bucket (shared per account)
# Raw perf_mon lands under databases/bb2/, derived CTAS tables + athena results under workgroups/bb2/
# ============================================================================

data "aws_iam_policy_document" "kms" {
  # Default key policy: the account manages the key and IAM policies grant access to it.
  statement {
    sid       = "AccountRoot"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.account_id}:root"]
    }
  }
  # CloudWatch Logs requires explicit key-policy access to encrypt log groups (IAM alone is not enough).
  statement {
    sid = "CloudWatchLogs"
    actions = [
      "kms:Encrypt*",
      "kms:Decrypt*",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:Describe*",
    ]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${local.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values = [
        "arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/bb-*-insights-*",
        "arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/kinesisfirehose/bb-*-insights-*",
      ]
    }
  }
  # Temporary grant for the BFD archive S3 sync fallback (archive.tf): allows BFD's reader role
  # to encrypt writes into the archive bucket. Scoped to S3 and that bucket only.
  # Remove the SSM parameter (writer_role_arn) and re-apply once the archive copy is complete.
  dynamic "statement" {
    for_each = local.bfd_writer_role != "" ? [1] : []
    content {
      sid       = "BfdArchiveWriter"
      actions   = ["kms:GenerateDataKey", "kms:Decrypt", "kms:DescribeKey"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = [local.bfd_writer_role]
      }
      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = ["s3.${local.region}.amazonaws.com"]
      }
      condition {
        test     = "StringEquals"
        variable = "kms:EncryptionContext:aws:s3:arn"
        values   = [local.bfd_archive_arn]
      }
    }
  }
}

resource "aws_kms_key" "insights" {
  count                   = local.create_shared ? 1 : 0
  description             = local.shared_prefix
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.kms.json

  tags = {
    Name = local.shared_prefix
  }
}

resource "aws_kms_alias" "insights" {
  count         = local.create_shared ? 1 : 0
  name          = "alias/${local.shared_prefix}"
  target_key_id = aws_kms_key.insights[0].key_id
}

data "aws_kms_alias" "insights" {
  count = local.create_shared ? 0 : 1
  name  = "alias/${local.shared_prefix}"
}

resource "aws_s3_bucket" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = local.bucket_name

  tags = {
    Name = local.bucket_name
  }
}

resource "aws_s3_bucket_versioning" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.insights[0].arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

data "aws_iam_policy_document" "bucket" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      local.bucket_arn,
      "${local.bucket_arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id
  policy = data.aws_iam_policy_document.bucket.json
}

resource "aws_s3_bucket_lifecycle_configuration" "insights" {
  count  = local.create_shared ? 1 : 0
  bucket = aws_s3_bucket.insights[0].id

  rule {
    id     = "cleanup"
    status = "Enabled"
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }

  # Weekly SQL only scans the report week of raw events; older raw files are kept for audit/recompute.
  # Transition to STANDARD_IA (not Glacier) so Athena can still query historical raw files directly.
  # NOTE: Do not expire workgroups/bb2/ because derived CTAS tables live alongside query results.
  rule {
    id     = "raw-to-ia"
    status = "Enabled"
    # STANDARD_IA bills a 128 KB minimum per object, so leave smaller objects in STANDARD.
    filter {
      and {
        prefix                   = "databases/${local.database}/"
        object_size_greater_than = 131072
      }
    }

    transition {
      days          = var.raw_ia_after_days
      storage_class = "STANDARD_IA"
    }
  }
}
