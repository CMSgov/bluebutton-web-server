# ============================================================================
# BFD archive (prod only, temporary)
# One-off audit copy of BFD's legacy bfd-insights-bb2-* bucket before the legacy account shuts down
# on 2026-12-18 (raw events, derived tables, and Athena results; current versions).
# Once audit retention is finalized, expire unneeded prefixes or remove the bucket.
#
# BFD bucket name and KMS key ARN are stored in SSM under /bb/prod/insights/bfd_archive/*
# so external account IDs stay out of this public repository. Until those parameters exist,
# the copy role has no cross-account read permissions.
# ============================================================================

locals {
  bfd_archive          = local.env == "prod" && var.bfd_archive_enabled
  bfd_archive_bucket   = "${local.shared_prefix}-bfd-archive-${local.account_id}"
  bfd_archive_arn      = "arn:aws:s3:::${local.bfd_archive_bucket}"
  bfd_archive_ssm_path = "/bb/${local.bucket_env}/insights/bfd_archive"

  bfd_params = local.bfd_archive ? zipmap(
    data.aws_ssm_parameters_by_path.bfd_archive[0].names,
    nonsensitive(data.aws_ssm_parameters_by_path.bfd_archive[0].values),
  ) : {}
  bfd_source_bucket  = lookup(local.bfd_params, "${local.bfd_archive_ssm_path}/source_bucket", "")
  bfd_source_kms_key = lookup(local.bfd_params, "${local.bfd_archive_ssm_path}/source_kms_key_arn", "")
  # Optional role ARN in BFD's account used for the S3 sync fallback (reads BFD and writes here).
  # Leave empty when no cross-account write grant is needed.
  bfd_writer_role = lookup(local.bfd_params, "${local.bfd_archive_ssm_path}/writer_role_arn", "")
}

data "aws_ssm_parameters_by_path" "bfd_archive" {
  count = local.bfd_archive ? 1 : 0
  path  = local.bfd_archive_ssm_path
}

resource "aws_s3_bucket" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = local.bfd_archive_bucket

  tags = {
    Name      = local.bfd_archive_bucket
    retention = "pending-audit-decision"
  }
}

resource "aws_s3_bucket_versioning" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id

  versioning_configuration {
    status = "Enabled"
  }
}

# Uses our insights KMS key so archived data has no dependency on BFD's KMS key after the copy finishes.
resource "aws_s3_bucket_server_side_encryption_configuration" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = local.kms_key_arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

data "aws_iam_policy_document" "bfd_archive_bucket" {
  dynamic "statement" {
    for_each = local.bfd_writer_role != "" ? [1] : []
    content {
      sid       = "BfdWriterList"
      actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
      resources = [local.bfd_archive_arn]
      principals {
        type        = "AWS"
        identifiers = [local.bfd_writer_role]
      }
    }
  }
  dynamic "statement" {
    for_each = local.bfd_writer_role != "" ? [1] : []
    content {
      sid       = "BfdWriterPut"
      actions   = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
      resources = ["${local.bfd_archive_arn}/bfd/*"]
      principals {
        type        = "AWS"
        identifiers = [local.bfd_writer_role]
      }
    }
  }
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      local.bfd_archive_arn,
      "${local.bfd_archive_arn}/*",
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

resource "aws_s3_bucket_policy" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id
  policy = data.aws_iam_policy_document.bfd_archive_bucket.json
}

resource "aws_s3_bucket_lifecycle_configuration" "bfd_archive" {
  count  = local.bfd_archive ? 1 : 0
  bucket = aws_s3_bucket.bfd_archive[0].id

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

  # Transition objects over 128 KB under bfd/ to GLACIER_IR (handles both S3 Batch and S3 sync copies).
  # GLACIER_IR supports instant reads (Athena-compatible) but bills a 128 KB minimum, so smaller objects stay in STANDARD.
  # No expiration rule is set until audit retention is finalized.
  rule {
    id     = "to-glacier-ir"
    status = "Enabled"
    filter {
      and {
        prefix                   = "bfd/"
        object_size_greater_than = 131072
      }
    }

    transition {
      days          = 0
      storage_class = "GLACIER_IR"
    }
  }
}

# ----------------------------------------------------------------------------
# S3 Batch Operations role for the archive copy
# Reads from BFD's bucket (requires BFD bucket and KMS key policy grants), writes to bfd/<key>,
# and stores the manifest and per-object completion report under batch/ for the audit trail.
# ----------------------------------------------------------------------------

data "aws_iam_policy_document" "bfd_copy_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["batchoperations.s3.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "bfd_copy" {
  count                = local.bfd_archive ? 1 : 0
  name                 = "${local.shared_prefix}-bfd-copy"
  path                 = local.iam_path
  assume_role_policy   = data.aws_iam_policy_document.bfd_copy_assume_role.json
  permissions_boundary = local.permissions_boundary
}

data "aws_iam_policy_document" "bfd_copy" {
  statement {
    sid = "ArchiveWrite"
    actions = [
      "s3:PutObject",
      "s3:PutObjectTagging",
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:GetBucketLocation",
      "s3:ListBucket",
    ]
    resources = [local.bfd_archive_arn, "${local.bfd_archive_arn}/*"]
  }
  statement {
    sid       = "ArchiveKms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [local.kms_key_arn]
  }

  dynamic "statement" {
    for_each = local.bfd_source_bucket != "" ? [1] : []
    content {
      sid = "BfdSourceRead"
      actions = [
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:GetObjectTagging",
        "s3:GetObjectAcl",
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:ListBucketVersions",
      ]
      resources = [
        "arn:aws:s3:::${local.bfd_source_bucket}",
        "arn:aws:s3:::${local.bfd_source_bucket}/*",
      ]
    }
  }
  dynamic "statement" {
    for_each = local.bfd_source_kms_key != "" ? [1] : []
    content {
      sid       = "BfdSourceKms"
      actions   = ["kms:Decrypt", "kms:DescribeKey"]
      resources = [local.bfd_source_kms_key]
    }
  }
}

resource "aws_iam_role_policy" "bfd_copy" {
  count  = local.bfd_archive ? 1 : 0
  name   = "${local.shared_prefix}-bfd-copy"
  role   = aws_iam_role.bfd_copy[0].id
  policy = data.aws_iam_policy_document.bfd_copy.json
}
