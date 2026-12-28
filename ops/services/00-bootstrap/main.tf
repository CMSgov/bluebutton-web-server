# ============================================================================
# Platform Module (CMS Cloud Terraservice Pattern)
# ============================================================================
module "platform" {
  source    = "../../modules/platform"
  providers = { aws = aws, aws.secondary = aws.secondary }

  app         = local.app
  env         = local.env
  root_module = "https://github.com/CMSgov/bluebutton-web-server/tree/main/ops/services/00-bootstrap"
  service     = local.service
}

locals {
  # Environment from workspace
  env          = terraform.workspace
  default_tags = module.platform.default_tags

  # Map platform outputs to local variables
  vpc_id               = module.platform.vpc_id
  public_subnet_ids    = module.platform.public_subnet_ids
  private_subnet_ids   = module.platform.private_subnet_ids
  kms_key_arn          = module.platform.kms_key_arn
  secondary_region     = var.secondary_region
  permissions_boundary = module.platform.permissions_boundary

  # Standardize service name
  service = "bootstrap"

  # CodeBuild configuration
  project_name             = "bb-${local.bucket_env}-web-server"
  static_site_project_name = "bb-${local.bucket_env}-site-static"
  repo_env                 = local.env == "sandbox" ? "prod" : local.env

  # Static site CodeBuild only in test account (deploys to Akamai NetStorage for all envs)
  create_static_site = local.env == "test"

  # Conditional resource creation (sandbox doesn't create resources, reuses prod)
  create_resources = local.env != "sandbox"

  # test runner lives in the VPC so integration tests can resolve *.bfd.cmscloud.local (BB2-5311)
  runner_in_vpc = local.create_resources && local.env == "test"
  # false until 20-microservices has created the api sg (fresh env)
  runner_vpc_ready = local.runner_in_vpc && length(try(data.aws_security_groups.runner_api[0].ids, [])) == 1
}

# ============================================================================
# Environment KMS Key (pre-existing, managed externally)
# Uses existing key: alias/bb-{env}-app-key
# ============================================================================
data "aws_kms_alias" "env" {
  name = "alias/bb-${local.env}-app-key-alias"
}

# ============================================================================
# ECR Repositories (Global/Shared)
# ============================================================================
resource "aws_kms_key" "ecr" {
  count                   = local.create_resources ? 1 : 0
  description             = "bb-${local.bucket_env}-ecr"
  deletion_window_in_days = 10
  enable_key_rotation     = true

  tags = {
    Name = "bb-${local.bucket_env}-ecr"
  }
}

resource "aws_kms_alias" "ecr" {
  count         = local.create_resources ? 1 : 0
  name          = "alias/bb-${local.bucket_env}-ecr"
  target_key_id = aws_kms_key.ecr[0].key_id
}

resource "aws_ecr_repository" "api" {
  count                = local.create_resources ? 1 : 0
  name                 = "bb-${local.bucket_env}-api"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.ecr[0].arn
  }

  tags = {
    Name    = "bb-${local.bucket_env}-api"
    service = "api"
  }
}

resource "aws_ecr_lifecycle_policy" "api" {
  count      = local.create_resources ? 1 : 0
  repository = aws_ecr_repository.api[0].name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep last 30 release images"
        selection = {
          tagStatus     = "tagged"
          tagPrefixList = ["r"]
          countType     = "imageCountMoreThan"
          countNumber   = 30
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 1
        }
        action = { type = "expire" }
      }
    ]
  })
}

# Falcon sensor image, copied in by ops/mirror-falcon-image.sh. Sandbox shares prod's, like the api repo.
# IMMUTABLE so nobody can re-point a tag under a running service.
resource "aws_ecr_repository" "crowdstrike_falcon" {
  count                = local.create_resources ? 1 : 0
  name                 = "bb-${local.bucket_env}-crowdstrike-falcon"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.ecr[0].arn
  }

  tags = {
    Name    = "bb-${local.bucket_env}-crowdstrike-falcon"
    service = "crowdstrike-falcon"
  }
}

resource "aws_ecr_lifecycle_policy" "crowdstrike_falcon" {
  count      = local.create_resources ? 1 : 0
  repository = aws_ecr_repository.crowdstrike_falcon[0].name

  # sensor versions get pushed a few times a year; keep enough to roll back
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep last 5 sensor versions"
        selection = {
          tagStatus      = "tagged"
          tagPatternList = ["*"]
          countType      = "imageCountMoreThan"
          countNumber    = 5
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      }
    ]
  })
}
