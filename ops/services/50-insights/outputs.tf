# Sensitive outputs contain the AWS account ID (marked sensitive by the platform module).
# Use `tofu output -raw <name>` when you need the value.
output "bucket_name" {
  value     = local.bucket_name
  sensitive = true
}

output "kms_key_arn" {
  value     = local.kms_key_arn
  sensitive = true
}

output "firehose_stream_name" {
  value = aws_kinesis_firehose_delivery_stream.perf_mon.name
}

output "weekly_lambda_name" {
  value = local.weekly_name
}

output "perf_mon_log_group" {
  value = local.perf_mon_log_group
}

output "bfd_archive_bucket" {
  value     = local.bfd_archive ? local.bfd_archive_bucket : null
  sensitive = true
}

output "bfd_copy_role_arn" {
  value     = local.bfd_archive ? aws_iam_role.bfd_copy[0].arn : null
  sensitive = true
}
