variable "enabled" {
  description = "Turn the Falcon sensor on for this task. When false, `containers` is just the app container, untouched."
  type        = bool
  default     = false
}

variable "app_container" {
  description = "The app's container definition (the same object you'd put in container_definitions). Only this container gets the sensor; sidecars stay as they are."
  type        = any
}

variable "entry_point" {
  description = <<-EOT
    The image's original ENTRYPOINT. The Falcon launcher becomes the entrypoint, and ECS/Docker drop the
    image's ENTRYPOINT and CMD once the task def sets one, so we pass the original startup back in here.
    Get it from the image you actually deploy:
      docker inspect --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}' <image>
  EOT
  type        = list(string)
  default     = []
}

variable "command" {
  description = "The image's original CMD (see entry_point). Ignored if app_container already sets command."
  type        = list(string)
  default     = []
}

variable "cpu_architecture" {
  description = "Task runtime_platform cpu_architecture. The init copy and the loader prefix differ per arch."
  type        = string
  default     = "ARM64"

  validation {
    condition     = contains(["ARM64", "X86_64"], var.cpu_architecture)
    error_message = "cpu_architecture must be ARM64 or X86_64."
  }
}

variable "image" {
  description = "Full falcon-container sensor image (repo:tag or repo@sha256:...). Mirror it into an IMMUTABLE ECR repo so the tag can't move under us."
  type        = string
  default     = ""
}

variable "cid_secret_arn" {
  description = "ARN of the secret holding the CrowdStrike CID (Secrets Manager or SSM SecureString, ECS takes either). The execution role has to be able to read it."
  type        = string
  default     = ""
}

variable "provisioning_token_secret_arn" {
  description = "ARN of the secret holding the CrowdStrike provisioning token. Same rules as cid_secret_arn."
  type        = string
  default     = ""
}

variable "sensor_tags" {
  description = "Grouping tags for the CrowdStrike console. CMS wants app, environment, cluster at minimum."
  type        = list(string)
  default     = []
}

variable "private_volume_suffix" {
  description = "Suffix for the sensor's writable volume name/path (CMS utility uses the container name). Keeps it unique per task."
  type        = string
  default     = "app"
}

variable "init_log_configuration" {
  description = "logConfiguration for the init container. Defaults to the app container's, with its own stream prefix."
  type        = any
  default     = null
}
