variable "perf_mon_log_group" {
  description = "Override for the perf_mon log group. Leave null to build it from the env's TARGET_ENV in SSM"
  type        = string
  default     = null
}

variable "subscribe_envs" {
  description = "Envs that get the perf_mon subscription filter. Check the log group has a free slot (max 2) first"
  type        = list(string)
  # Sandbox took BFD's impl-perf-mon slot on 2026-11-23; prod took prod-perf-mon on 2026-12-10.
  default = ["test", "sandbox", "prod"]
}

variable "schedule_envs" {
  description = "Envs whose weekly run is on a schedule"
  type        = list(string)
  default     = ["test", "sandbox", "prod"]
}

variable "weekly_schedules" {
  description = "Weekly tables lambda schedule per env (same as BFD for sandbox/prod)"
  type        = map(string)
  default = {
    test = "cron(40 09 ? * 2 *)"
    # Scheduled after BFD's legacy prod run (10:10 UTC) so our CSVs land last during transition.
    # Move sandbox back to 09:10 UTC and prod to 10:10 UTC after BFD shuts down on 2026-12-18.
    sandbox = "cron(30 10 ? * 2 *)"
    prod    = "cron(40 10 ? * 2 *)"
  }
}

variable "projection_first_year" {
  description = "First year in the dt partition projection (no raw data in this account before 2026)"
  type        = number
  default     = 2026
}

variable "projection_last_year" {
  description = "Last year in the dt partition projection. Bump it before it runs out"
  type        = number
  default     = 2035
}

variable "incoming_records_alarm_envs" {
  description = "Subscribed envs that alarm when the perf_mon firehose stops getting records. test is left out, it gets shut off after hours"
  type        = list(string)
  default     = ["sandbox", "prod"]
}

variable "incoming_records_alarm_hours" {
  description = "Hours in a row with no records before the firehose alarm fires"
  type        = number
  default     = 3
}

variable "firehose_buffer_interval" {
  description = "Firehose buffer interval in seconds"
  type        = number
  default     = 300
}

variable "firehose_buffer_size" {
  description = "Firehose buffer size in MB"
  type        = number
  default     = 5
}

variable "raw_ia_after_days" {
  description = "Days before raw perf_mon objects move to STANDARD_IA"
  type        = number
  default     = 30
}

variable "cdap_export_envs" {
  description = <<-EOT
  Envs whose weekly run sends latest_*.csv to the CDAP 550-insights bucket. The bucket + KMS key come from
  SSM /bb/<account env>/insights/cdap_export/{bucket,kms_key_arn} (kept out of this public repo), and CDAP
  has to allowlist the weekly lambda role first
  EOT
  type        = list(string)
  # Sandbox has exported impl since 2026-12-02; prod has exported its two tables since 2026-12-14.
  default = ["sandbox", "prod"]
}

variable "cdap_export_tables" {
  description = "Which latest_*.csv files each env sends. one writer per file: sandbox sends impl, prod the prod ones"
  type        = map(list(string))
  default = {
    sandbox = ["impl_global_state"]
    prod    = ["prod_global_state", "prod_global_state_per_app"]
  }
}

variable "bfd_archive_enabled" {
  description = "Prod only: bucket + S3 Batch Operations role for the one-off audit copy of BFD's insights bucket. Turn off (after emptying the bucket) once the audit is done"
  type        = bool
  default     = true
}
