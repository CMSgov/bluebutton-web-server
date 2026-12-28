# Falcon sensor for one Fargate task. Does what the CMS patching utility does (CLDSPT-117173),
# just in tofu so any of our task defs can use it.
#
# When enabled:
#   - an init container copies the sensor into a shared volume and exits
#   - the app starts through the Falcon launcher, which then runs the original command
#   - app gets SYS_PTRACE + the sensor volumes; CID/token come from Secrets Manager
#   - app waits for init to exit 0, so it never runs without the sensor
#
# Heads up: a tmpfs on /tmp hides the sensor mount on Fargate (first test deploy died on
# "ld-linux-aarch64.so.1: No such file or directory"), so we swap that tmpfs for a task volume.
# Everything else on the app container (mounts, secrets, env, dependsOn) is kept as is.

locals {
  mount_path = "/tmp/CrowdStrike"
  init_name  = "crowdstrike-falcon-init-container"

  volume_name         = "crowdstrike-falcon-volume"
  private_volume_name = "crowdstrike-private-${var.private_volume_suffix}"
  private_init_path   = "/tmp/CrowdStrike-private-${var.private_volume_suffix}"
  private_app_path    = "/tmp/CrowdStrike-private"

  # copied from the CMS utility output; arm64 also needs the aarch64 loader
  init_commands = {
    ARM64  = "chmod u+rwx ${local.mount_path} && mkdir -p ${local.mount_path}/rootfs/lib && cp /lib/ld-linux-aarch64.so.1 ${local.mount_path}/rootfs/lib/ && cp -r /bin /etc /lib64 /usr /entrypoint-ecs.sh ${local.mount_path}/rootfs && chmod -R a=rX ${local.mount_path} && chmod -R a=rwX ${local.private_init_path}"
    X86_64 = "chmod u+rwx ${local.mount_path} && mkdir -p ${local.mount_path}/rootfs && cp -r /bin /etc /lib64 /usr /entrypoint-ecs.sh ${local.mount_path}/rootfs && chmod -R a=rX ${local.mount_path} && chmod -R a=rwX ${local.private_init_path}"
  }

  # starts the sensor, then the app's own entrypoint + command
  entrypoint_prefixes = {
    ARM64 = [
      "${local.mount_path}/rootfs/lib/ld-linux-aarch64.so.1",
      "--library-path", "${local.mount_path}/rootfs/lib64",
      "${local.mount_path}/rootfs/bin/bash",
      "${local.mount_path}/rootfs/entrypoint-ecs.sh",
    ]
    X86_64 = [
      "${local.mount_path}/rootfs/lib64/ld-linux-x86-64.so.2",
      "--library-path", "${local.mount_path}/rootfs/lib64",
      "${local.mount_path}/rootfs/bin/bash",
      "${local.mount_path}/rootfs/entrypoint-ecs.sh",
    ]
  }

  app = var.app_container

  # whatever the app already has, or empty (coalesce(x, []) chokes on tuples of objects)
  app_mounts  = try(concat(local.app.mountPoints), [])
  app_depends = try(concat(local.app.dependsOn), [])
  app_secrets = try(concat(local.app.secrets), [])
  app_env     = try(concat(local.app.environment), [])
  app_linux   = try(merge(local.app.linuxParameters), {})
  app_tmpfs   = try(concat(local.app.linuxParameters.tmpfs), [])

  # tmpfs on /tmp hides the sensor mounts, see top of file
  tmp_tmpfs       = [for t in local.app_tmpfs : t if trimsuffix(t.containerPath, "/") == "/tmp"]
  other_tmpfs     = [for t in local.app_tmpfs : t if trimsuffix(t.containerPath, "/") != "/tmp"]
  tmp_volume_name = "crowdstrike-app-tmp-${var.private_volume_suffix}"
  tmp_volumes     = length(local.tmp_tmpfs) > 0 ? [local.tmp_volume_name] : []
  tmp_mounts      = [for v in local.tmp_volumes : { sourceVolume = v, containerPath = "/tmp", readOnly = false }]

  # Fargate volumes come up root 0755 and bb-api runs as boton, so init (root) chmods /tmp to 1777.
  # TODO: move the certstore + gunicorn tmp to a tmpfs outside /tmp so the TLS key stays in memory.
  init_tmp_path   = "/crowdstrike-app-tmp"
  init_tmp_mounts = [for v in local.tmp_volumes : { sourceVolume = v, containerPath = local.init_tmp_path, readOnly = false }]
  init_tmp_cmd    = length(local.tmp_volumes) > 0 ? " && chmod 1777 ${local.init_tmp_path}" : ""
  app_cap_add     = try(concat(local.app.linuxParameters.capabilities.add), [])
  app_caps        = try(merge(local.app.linuxParameters.capabilities), {})

  app_command = try(local.app.command, null) != null ? local.app.command : var.command

  init_container = {
    name                   = local.init_name
    image                  = var.image
    essential              = false
    readonlyRootFilesystem = true # only writes to the shared volumes
    user                   = "0:0"
    entryPoint             = ["/bin/bash", "-c", "${local.init_commands[var.cpu_architecture]}${local.init_tmp_cmd}"]
    mountPoints = concat([
      { sourceVolume = local.volume_name, containerPath = local.mount_path, readOnly = false },
      { sourceVolume = local.private_volume_name, containerPath = local.private_init_path, readOnly = false },
    ], local.init_tmp_mounts)
    logConfiguration = var.init_log_configuration != null ? var.init_log_configuration : merge(
      local.app.logConfiguration,
      { options = merge(local.app.logConfiguration.options, { "awslogs-stream-prefix" = "crowdstrike-falcon-init" }) }
    )
  }

  patched_app = merge(local.app, {
    entryPoint = concat(local.entrypoint_prefixes[var.cpu_architecture], var.entry_point)
    command    = local.app_command

    # /tmp first, it's the parent of the sensor mounts
    mountPoints = concat(local.tmp_mounts, local.app_mounts, [
      { sourceVolume = local.volume_name, containerPath = local.mount_path, readOnly = true },
      { sourceVolume = local.private_volume_name, containerPath = local.private_app_path, readOnly = false },
    ])

    # add SYS_PTRACE, drop the /tmp tmpfs (it's a volume now), keep the rest
    linuxParameters = merge(local.app_linux, {
      tmpfs = length(local.other_tmpfs) > 0 ? local.other_tmpfs : null
      capabilities = merge(local.app_caps, {
        add = distinct(concat(local.app_cap_add, ["SYS_PTRACE"]))
      })
    })

    # SUCCESS not COMPLETE, so a failed sensor copy keeps the app from starting
    dependsOn = concat(local.app_depends, [
      { containerName = local.init_name, condition = "SUCCESS" }
    ])

    # same names the CMS utility uses
    secrets = concat(local.app_secrets, [
      { name = "FALCONCTL_OPT_CID", valueFrom = var.cid_secret_arn },
      { name = "FALCONCTL_OPT_PROVISIONING_TOKEN", valueFrom = var.provisioning_token_secret_arn },
    ])
    environment = concat(local.app_env, [
      { name = "FALCONCTL_OPT_TAGS", value = join(",", var.sensor_tags) },
    ])
  })
}

# fail at plan time instead of shipping a task that won't start
resource "terraform_data" "checks" {
  count = var.enabled ? 1 : 0

  lifecycle {
    precondition {
      condition     = var.image != ""
      error_message = "crowdstrike_falcon: image is required when enabled."
    }
    precondition {
      condition     = var.cid_secret_arn != "" && var.provisioning_token_secret_arn != ""
      error_message = "crowdstrike_falcon: cid_secret_arn and provisioning_token_secret_arn are required when enabled."
    }
    precondition {
      condition     = length(var.entry_point) + length(coalesce(local.app_command, [])) > 0
      error_message = "crowdstrike_falcon: set entry_point and/or command (the image's original ENTRYPOINT/CMD), ECS ignores the image's once the launcher takes over."
    }
    precondition {
      condition     = length(var.sensor_tags) > 0
      error_message = "crowdstrike_falcon: sensor_tags should include at least app, env and cluster."
    }
  }
}
