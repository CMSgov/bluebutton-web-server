# terraform/services/20-microservices/ecs.tf
# Note: ECS Cluster is managed by 10-cluster service and referenced via data source

locals {
  # app container per service, pulled out so the Falcon module can patch it
  app_containers = {
    for k, v in nonsensitive(local.service_config) : k => {
      name      = "${local.app_prefix}-${local.workspace}-${k}"
      image     = "${local.ecr_repository_url}:${local.resolved_image_tag}"
      essential = true

      readonlyRootFilesystem = true

      portMappings = [{
        containerPort = v.port
        protocol      = "tcp"
      }]

      linuxParameters = {
        initProcessEnabled = true
        tmpfs = [{
          containerPath = "/tmp"
          size          = 256
          mountOptions  = ["rw", "noexec", "nosuid"]
        }]
      }

      environment = local.all_environment
      secrets     = local.all_secrets
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.ecs[k].name
          "awslogs-region"        = data.aws_region.current.region
          "awslogs-stream-prefix" = "ecs"
        }
      }
    }
  }
}

# Falcon sensor on the app container (CLDSPT-117173). Only on for workspaces in
# var.crowdstrike_falcon_envs, otherwise the app container is left alone.
module "falcon" {
  source   = "../../modules/crowdstrike_falcon"
  for_each = nonsensitive(local.service_config)

  enabled          = local.falcon_enabled
  app_container    = local.app_containers[each.key]
  cpu_architecture = "ARM64"

  # bb-api image has no ENTRYPOINT, just this CMD
  command = ["/home/boton/bb/ops/containers/bb-api/scripts/internal/entrypoint.bash"]

  image                         = local.falcon_image
  cid_secret_arn                = local.falcon_cid_arn
  provisioning_token_secret_arn = local.falcon_token_arn
  sensor_tags                   = [local.app_prefix, local.workspace, data.aws_ecs_cluster.main.cluster_name, each.key]
  private_volume_suffix         = each.key
}

# ECS Task Definition
resource "aws_ecs_task_definition" "ecs_task" {
  for_each = nonsensitive(local.service_config)
  family   = "${local.app_prefix}-${local.workspace}-${each.key}-family"

  # keep old revisions ACTIVE so we can roll back with a plain update-service; clean up by hand
  skip_destroy = true

  # Using jsonencode instead of templatefile for better maintainability
  # falcon init (if on) + app + datadog
  container_definitions = jsonencode(concat(module.falcon[each.key].containers, [{
    name      = "datadog-agent"
    image     = "public.ecr.aws/datadog/agent:7.82.1-fips"
    essential = false

    readonlyRootFilesystem = true

    mountPoints = [
      {
        sourceVolume  = "datadog-run"
        containerPath = "/var/run/datadog"
        readOnly      = false
      },
      {
        sourceVolume  = "datadog-tmp"
        containerPath = "/tmp"
        readOnly      = false
      },
      {
        sourceVolume  = "datadog-etc"
        containerPath = "/etc/datadog-agent"
        readOnly      = false
      },
      {
        sourceVolume  = "datadog-confd"
        containerPath = "/etc/datadog-agent/conf.d"
        readOnly      = false
      }
    ]

    environment = [
      {
        name  = "DD_SITE"
        value = "ddog-gov.com"
      },
      {
        name  = "ECS_FARGATE"
        value = "true"
      },
      {
        name  = "DD_APM_ENABLED"
        value = "true"
      },
      {
        name  = "DD_ENV"
        value = local.workspace
      },
      {
        # Tags to add to hosts
        # separated by spaces
        # https://docs.datadoghq.com/containers/docker/?tab=linux#environment-variables
        name  = "DD_TAGS"
        value = "environment:${local.workspace} application:${local.app}"
      },
      {
        name  = "DD_APM_NON_LOCAL_TRAFFIC"
        value = "false"
      },
      {
        name  = "DD_LOGS_ENABLED"
        value = "false" # DD logging is currently not approved
      },
      {
        name  = "DD_ECS_TASK_COLLECTION_ENABLED"
        value = "true"
      },
      {
        # not supported on fed site
        # https://docs.datadoghq.com/tracing/configure_data_security/?tab=environmentvariables#telemetry-collection
        name  = "DD_APM_TELEMETRY_ENABLED"
        value = "false"
      },
    ]

    secrets = [
      {
        name      = "DD_API_KEY"
        valueFrom = "arn:aws:secretsmanager:${var.region}:${sensitive(data.aws_ssm_parameter.bcda_account_id.value)}:secret:/cdap/bb/${local.workspace}/datadog/agents/api-key"
      },
    ]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.ecs[each.key].name
        "awslogs-region"        = data.aws_region.current.region
        "awslogs-stream-prefix" = "ecs"
      }
    }

    healthCheck = {
      retries     = 3
      command     = ["CMD-SHELL", "agent health"]
      timeout     = 5
      interval    = 30
      startPeriod = 15
    }
  }]))

  task_role_arn            = aws_iam_role.task[each.key].arn
  execution_role_arn       = aws_iam_role.execution[each.key].arn
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  requires_compatibilities = ["FARGATE"]

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  tags = { Name = "${local.app_prefix}-${local.workspace}-${each.key}-task" }

  dynamic "volume" {
    for_each = concat([
      "datadog-run",
      "datadog-tmp",
      "datadog-etc",
      "datadog-confd"
    ], module.falcon[each.key].volume_names)
    content {
      name = volume.value
    }
  }
}

# ECS Service
resource "aws_ecs_service" "ecs_service" {
  for_each               = nonsensitive(local.service_config)
  name                   = "${local.app_prefix}-${local.workspace}-${each.key}-service"
  cluster                = data.aws_ecs_cluster.main.arn
  task_definition        = aws_ecs_task_definition.ecs_task[each.key].arn
  desired_count          = each.value.count
  enable_execute_command = true
  launch_type            = "FARGATE"
  platform_version       = "LATEST"

  network_configuration {
    assign_public_ip = false
    subnets          = local.private_subnets
    security_groups  = [aws_security_group.ecs_sg[each.key].id]
  }

  # Attach to ALB if enabled
  dynamic "load_balancer" {
    for_each = each.value.alb ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.tg[each.key].arn
      container_name   = "${local.app_prefix}-${local.workspace}-${each.key}"
      container_port   = each.value.port
    }
  }

  # Give containers time to start before health checks fail them
  health_check_grace_period_seconds = each.value.alb ? 60 : null

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  lifecycle {
    ignore_changes = [desired_count, task_definition]
  }

  tags = { Name = "${local.app_prefix}-${local.workspace}-${each.key}-service" }
}

# Auto Scaling Target
resource "aws_appautoscaling_target" "ecs_autoscale" {
  for_each           = nonsensitive({ for k, v in local.service_config : k => v if v.autoscale_enabled })
  max_capacity       = each.value.max_capacity
  min_capacity       = each.value.min_capacity
  resource_id        = "service/${local.cluster_name}/${aws_ecs_service.ecs_service[each.key].name}"
  scalable_dimension = "ecs:service:DesiredCount"
  service_namespace  = "ecs"
}

# Auto Scaling Policy - CPU
resource "aws_appautoscaling_policy" "ecs_cpu_policy" {
  for_each           = nonsensitive({ for k, v in local.service_config : k => v if v.autoscale_enabled })
  name               = "scale_on_cpu"
  policy_type        = "TargetTrackingScaling"
  resource_id        = aws_appautoscaling_target.ecs_autoscale[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.ecs_autoscale[each.key].scalable_dimension
  service_namespace  = aws_appautoscaling_target.ecs_autoscale[each.key].service_namespace

  target_tracking_scaling_policy_configuration {
    target_value = var.cpu_target_value
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

# Auto Scaling Policy - Memory
resource "aws_appautoscaling_policy" "ecs_memory_policy" {
  for_each           = nonsensitive({ for k, v in local.service_config : k => v if v.autoscale_enabled })
  name               = "scale_on_mem"
  policy_type        = "TargetTrackingScaling"
  resource_id        = aws_appautoscaling_target.ecs_autoscale[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.ecs_autoscale[each.key].scalable_dimension
  service_namespace  = aws_appautoscaling_target.ecs_autoscale[each.key].service_namespace

  target_tracking_scaling_policy_configuration {
    target_value = var.memory_target_value
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageMemoryUtilization"
    }
  }
}

# morning peak pre-scaling, don't apply between 4:45 and 5:40 ET
locals {
  peak_scaling_services = nonsensitive({
    for k, v in local.service_config : k => v
    if v.autoscale_enabled && contains(var.peak_scaling.envs, local.workspace)
  })
}

resource "aws_appautoscaling_scheduled_action" "peak_scale_up" {
  for_each           = local.peak_scaling_services
  name               = "${local.app_prefix}-${local.workspace}-${each.key}-peak-scale-up"
  service_namespace  = aws_appautoscaling_target.ecs_autoscale[each.key].service_namespace
  resource_id        = aws_appautoscaling_target.ecs_autoscale[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.ecs_autoscale[each.key].scalable_dimension
  schedule           = var.peak_scaling.scale_up_cron
  timezone           = var.peak_scaling.timezone

  scalable_target_action {
    min_capacity = var.peak_scaling.min_capacity
    max_capacity = max(each.value.max_capacity, var.peak_scaling.min_capacity)
  }
}

# back to baseline, cpu/mem policies drain the extra tasks
resource "aws_appautoscaling_scheduled_action" "peak_scale_down" {
  for_each           = local.peak_scaling_services
  name               = "${local.app_prefix}-${local.workspace}-${each.key}-peak-scale-down"
  service_namespace  = aws_appautoscaling_target.ecs_autoscale[each.key].service_namespace
  resource_id        = aws_appautoscaling_target.ecs_autoscale[each.key].resource_id
  scalable_dimension = aws_appautoscaling_target.ecs_autoscale[each.key].scalable_dimension
  schedule           = var.peak_scaling.scale_down_cron
  timezone           = var.peak_scaling.timezone

  scalable_target_action {
    min_capacity = each.value.min_capacity
    max_capacity = each.value.max_capacity
  }

  # aws chokes on parallel writes to the same target
  depends_on = [aws_appautoscaling_scheduled_action.peak_scale_up]
}
