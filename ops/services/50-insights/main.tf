# ============================================================================
# Platform Module (CMS Cloud Terraservice Pattern)
# ============================================================================
module "platform" {
  source    = "../../modules/platform"
  providers = { aws = aws, aws.secondary = aws.secondary }

  app         = local.app
  env         = local.env
  service     = local.service
  root_module = "https://github.com/CMSgov/bluebutton-web-server/tree/main/ops/services/50-insights"
}

# TARGET_ENV from 01-config (SOPS seed); the app uses this to name its log groups.
data "aws_ssm_parameter" "target_env" {
  name = "/bb/${local.env}/app/nonsensitive/target_env"
}

# Shared by prod and sandbox (same account), so this hangs off bucket_env.
locals {
  cdap_ssm_path = "/bb/${local.bucket_env}/insights/cdap_export"
}

data "aws_ssm_parameters_by_path" "cdap_export" {
  path = local.cdap_ssm_path
}

# ============================================================================
# Locals
# ============================================================================

locals {
  # Required by root.tofu.tf (symlinked)
  env     = terraform.workspace
  service = "insights"

  default_tags         = module.platform.default_tags
  account_id           = module.platform.account_id
  region               = module.platform.primary_region
  permissions_boundary = module.platform.permissions_boundary
  iam_path             = "/delegatedadmin/developer/"

  # Sandbox lives in the prod account, so it reuses prod's bucket, Glue DB, Athena workgroup,
  # and Lambdas, adding only its own Firehose, Glue table, and schedule. Apply prod before sandbox.
  create_shared = local.env != "sandbox"
  shared_prefix = "bb-${local.bucket_env}-insights"
  env_prefix    = "bb-${local.env}-insights"

  # Weekly SQL and CDAP CSVs still use BFD-era env names (impl instead of sandbox).
  # Keeping them means the ~5k lines of SQL and downstream dashboards stay untouched.
  table_env  = local.env == "sandbox" ? "impl" : local.env
  database   = "bb2"
  workgroup  = "bb2"
  raw_prefix = "databases/${local.database}/events-${local.table_env}-perf-mon"

  bucket_name = "${local.shared_prefix}-${local.account_id}"
  bucket_arn  = "arn:aws:s3:::${local.bucket_name}"
  kms_key_arn = local.create_shared ? aws_kms_key.insights[0].arn : data.aws_kms_alias.insights[0].target_key_arn

  processor_name    = "${local.shared_prefix}-firehose-processor"
  weekly_name       = "${local.shared_prefix}-weekly-tables"
  processor_arn     = "arn:aws:lambda:${local.region}:${local.account_id}:function:${local.processor_name}"
  weekly_lambda_arn = "arn:aws:lambda:${local.region}:${local.account_id}:function:${local.weekly_name}"

  # Matches the app's log group name: /bb/{TARGET_ENV}/app/perf_mon.log (sandbox's TARGET_ENV is impl).
  # var.perf_mon_log_group takes precedence if set.
  # The parameter is under nonsensitive/, but the AWS provider marks all SSM values sensitive.
  target_env         = nonsensitive(data.aws_ssm_parameter.target_env.value)
  perf_mon_log_group = coalesce(var.perf_mon_log_group, "/bb/${local.target_env}/app/perf_mon.log")
  subscribe          = contains(var.subscribe_envs, local.env)
  scheduled          = contains(var.schedule_envs, local.env)

  # CDAP export target is read from SSM so external account/bucket IDs stay out of this public repo.
  # get-parameters-by-path returns an empty list (instead of failing) when the parameters do not exist yet.
  cdap_params         = zipmap(data.aws_ssm_parameters_by_path.cdap_export.names, nonsensitive(data.aws_ssm_parameters_by_path.cdap_export.values))
  cdap_export_bucket  = lookup(local.cdap_params, "${local.cdap_ssm_path}/bucket", "")
  cdap_export_kms_key = lookup(local.cdap_params, "${local.cdap_ssm_path}/kms_key_arn", "")
  cdap_export         = contains(var.cdap_export_envs, local.env)
}
