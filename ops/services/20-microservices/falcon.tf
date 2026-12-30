# CrowdStrike Falcon sensor (CMS requires it on all ECS tasks, CLDSPT-117173).
# The real work is in ../../modules/crowdstrike_falcon, this just looks up the inputs.
#
# To turn it on for a workspace:
#   1. push the image with ops/mirror-falcon-image.sh (00-bootstrap makes the ECR repo)
#   2. add /bb2/<secrets_env>/crowdstrike/cid and .../provisioning_token to Secrets Manager
#      (not under .../app/, that whole path gets loaded into the container env)
#   3. add the workspace to crowdstrike_falcon_envs, plan (only the task def should change), apply

variable "crowdstrike_falcon_envs" {
  description = "Workspaces that run the Falcon sensor. Roll out test -> sandbox -> prod."
  type        = list(string)
  default     = ["test", "sandbox", "prod"]
}

variable "crowdstrike_falcon_image_tag" {
  description = "falcon-container tag in our ECR mirror. Use whatever CMS recommends on the ticket."
  type        = string
  default     = "8.13.0-8303"
}

locals {
  falcon_enabled = contains(var.crowdstrike_falcon_envs, local.workspace)
}

# sandbox shares prod's ECR, same as the api repo
data "aws_ecr_repository" "falcon" {
  count = local.falcon_enabled ? 1 : 0
  name  = "${local.app_prefix}-${local.bucket_env}-crowdstrike-falcon"
}

# just the ARNs, ECS reads the values at task start
data "aws_secretsmanager_secret" "falcon_cid" {
  count = local.falcon_enabled ? 1 : 0
  name  = "/bb2/${local.secrets_env}/crowdstrike/cid"
}

data "aws_secretsmanager_secret" "falcon_token" {
  count = local.falcon_enabled ? 1 : 0
  name  = "/bb2/${local.secrets_env}/crowdstrike/provisioning_token"
}

locals {
  falcon_image     = local.falcon_enabled ? "${data.aws_ecr_repository.falcon[0].repository_url}:${var.crowdstrike_falcon_image_tag}" : ""
  falcon_cid_arn   = local.falcon_enabled ? data.aws_secretsmanager_secret.falcon_cid[0].arn : ""
  falcon_token_arn = local.falcon_enabled ? data.aws_secretsmanager_secret.falcon_token[0].arn : ""
}
