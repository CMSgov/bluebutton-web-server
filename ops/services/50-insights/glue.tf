# ============================================================================
# Glue database + Athena workgroup (shared), events_{env}_perf_mon table (per env)
# Names match BFD (db bb2, workgroup bb2, events_{env}_perf_mon) so the SQL doesn't change
# ============================================================================

resource "aws_glue_catalog_database" "bb2" {
  count       = local.create_shared ? 1 : 0
  name        = local.database
  description = "BB2 insights (moved from BFD legacy)"
}

resource "aws_athena_workgroup" "bb2" {
  count = local.create_shared ? 1 : 0
  name  = local.workgroup

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    # CTAS tables land under <output>/tables/<uuid>/, same layout as BFD
    result_configuration {
      output_location = "s3://${local.bucket_name}/workgroups/${local.workgroup}/"

      encryption_configuration {
        encryption_option = "SSE_KMS"
        kms_key_arn       = local.kms_key_arn
      }
    }
  }
}

# ----------------------------------------------------------------------------
# events_{env}_perf_mon table
# ----------------------------------------------------------------------------

# We own the full table schema in OpenTofu instead of letting a crawler infer it. The weekly SQL reads
# columns that only appear on certain events (group_timestamp, resp_app_name, ...), so inferring a schema
# from a small sample breaks the CTAS build. Columns are merged from BFD's prod, impl, and test tables
# (prod types take precedence). Add any new app log fields to schema/perf_mon_columns.json.
locals {
  perf_mon_columns = jsondecode(file("${path.module}/schema/perf_mon_columns.json"))
}

resource "aws_glue_catalog_table" "perf_mon" {
  name          = "events_${local.table_env}_perf_mon"
  database_name = local.database
  table_type    = "EXTERNAL_TABLE"

  # Partition projection lets Athena resolve partitions directly without a Glue crawler.
  # This avoids crawler lag or failures causing a partial weekly build (which would then be skipped on rerun).
  # Values are zero-padded string enums because the weekly SQL compares them as strings (e.g. partition_2 >= '09').
  parameters = {
    classification  = "json"
    compressionType = "gzip"
    typeOfData      = "file"

    "projection.enabled"            = "true"
    "projection.dt.type"            = "enum"
    "projection.dt.values"          = join(",", [for y in range(var.projection_first_year, var.projection_last_year + 1) : tostring(y)])
    "projection.partition_1.type"   = "enum"
    "projection.partition_1.values" = join(",", [for m in range(1, 13) : format("%02d", m)])
    "projection.partition_2.type"   = "enum"
    "projection.partition_2.values" = join(",", [for dd in range(1, 32) : format("%02d", dd)])
    "projection.partition_3.type"   = "enum"
    "projection.partition_3.values" = join(",", [for h in range(0, 24) : format("%02d", h)])
    "storage.location.template"     = "s3://${local.bucket_name}/${local.raw_prefix}/dt=$${dt}/$${partition_1}/$${partition_2}/$${partition_3}/"
  }

  # Firehose writes dt=yyyy/MM/dd/HH, so only the first level is Hive-style; the template above maps the rest.
  dynamic "partition_keys" {
    for_each = ["dt", "partition_1", "partition_2", "partition_3"]
    content {
      name = partition_keys.value
      type = "string"
    }
  }

  storage_descriptor {
    location      = "s3://${local.bucket_name}/${local.raw_prefix}/"
    input_format  = "org.apache.hadoop.mapred.TextInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"

    ser_de_info {
      serialization_library = "org.openx.data.jsonserde.JsonSerDe"
    }

    dynamic "columns" {
      for_each = local.perf_mon_columns
      content {
        name = columns.value.name
        type = columns.value.type
      }
    }
  }

  depends_on = [aws_glue_catalog_database.bb2]
}
