output "containers" {
  description = "Container definitions to put in place of the app container: [init, patched app] when enabled, [app] when not. Concat your sidecars after this."
  # image URL has the account ID in it
  sensitive = true
  # for/if because a ternary won't take two different object shapes
  value = concat(
    [for c in [local.init_container, local.patched_app] : c if var.enabled],
    [for c in [var.app_container] : c if !var.enabled],
  )
}

output "volume_names" {
  description = "Task-level (ephemeral) volumes the sensor needs. Add one `volume { name = ... }` per entry."
  value       = var.enabled ? concat([local.volume_name, local.private_volume_name], local.tmp_volumes) : []
}
