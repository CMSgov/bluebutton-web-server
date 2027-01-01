locals {
  fhir_endpoints = [
    "Coverage",
    "ExplanationOfBenefit",
    "Patient",
  ]

  bb_users = {
    "00000" : data.aws_ssm_parameter.datadog_bbuser00000_access_token.value,
    "10000" : data.aws_ssm_parameter.datadog_bbuser10000_access_token.value,
  }

  versions = ["2", "3"]

  fhir_endpoint_tests = [
    for product in setproduct(
      local.fhir_endpoints,
      local.versions,
      keys(local.bb_users)
      ) : {
      endpoint = product[0],
      version  = product[1],
      bb_user  = { key = product[2], value = local.bb_users[product[2]] }
    }
  ]
}

resource "datadog_synthetics_test" "fhir_endpoints" {
  for_each = { for obj in local.fhir_endpoint_tests : "${local.app}-${local.env}-v${obj.version}-${obj.endpoint}-BBUser${obj.bb_user.key}" => obj }

  name    = each.key
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${each.key} has failed."

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 900
    monitor_name         = "[${upper(local.env)}] [${local.app}] Synthetics — ${each.key}"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  config_variable {
    name    = "BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN"
    type    = "text"
    secure  = true
    pattern = each.value.bb_user.value
  }

  dynamic "config_variable" {
    for_each = local.env == "test" ? [1] : []
    content {
      name    = "AKAMAI_COOKIE"
      type    = "text"
      secure  = true
      pattern = data.aws_ssm_parameter.bb_akamai_aca_token.value
    }
  }

  request_headers = merge(
    { Authorization = "Bearer {{ BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN }}" },
    local.env == "test" ? { cookie = "{{ AKAMAI_COOKIE }}" } : {}
  )

  request_definition {
    method = "GET"
    url    = "${local.hostname_url_normalized}/v${each.value.version}/fhir/${each.value.endpoint}"
  }

  assertion {
    type     = "statusCode"
    operator = "is"
    target   = "200"
  }

  assertion {
    type     = "header"
    operator = "is"
    target   = "application/fhir+json"
    property = "content-type"
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.resourceType"
      operator         = "is"
      targetvalue      = "Bundle"
      elementsoperator = "everyElementMatches"
    }
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.type"
      operator         = "is"
      targetvalue      = "searchset"
      elementsoperator = "everyElementMatches"
    }
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.id"
      operator         = "matches"
      targetvalue      = "^[0-9a-zA-Z]{8}-[0-9a-zA-Z]{4}-[0-9a-zA-Z]{4}-[0-9a-zA-Z]{4}-[0-9a-zA-Z]{12}$" # a UUID
      elementsoperator = "everyElementMatches"
    }
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.entry[*].resource.id"
      operator         = "matches"
      targetvalue      = "^([\\w-]+-)?-\\d+$" # a negative number, possibly preceeded with some claim type and another dash
      elementsoperator = "everyElementMatches"
    }
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.entry[*].resource.resourceType"
      operator         = "is"
      targetvalue      = each.value.endpoint
      elementsoperator = "everyElementMatches"
    }
  }
}

locals {
  userinfo_endpoint_tests = [
    for product in setproduct(
      local.versions,
      keys(local.bb_users)
      ) : {
      version = product[0],
      bb_user = { key = product[1], value = local.bb_users[product[1]] }
    }
  ]
}

resource "datadog_synthetics_test" "userinfo_endpoints" {
  for_each = { for obj in local.userinfo_endpoint_tests : "${local.app}-${local.env}-v${obj.version}-userinfo-BBUser${obj.bb_user.key}" => obj }

  name    = each.key
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${each.key} has failed."

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 900
    monitor_name         = "[${upper(local.env)}] [${local.app}] Synthetics — ${each.key}"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  config_variable {
    name    = "BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN"
    type    = "text"
    secure  = true
    pattern = each.value.bb_user.value
  }

  dynamic "config_variable" {
    for_each = local.env == "test" ? [1] : []
    content {
      name    = "AKAMAI_COOKIE"
      type    = "text"
      secure  = true
      pattern = data.aws_ssm_parameter.bb_akamai_aca_token.value
    }
  }

  request_headers = merge(
    { Authorization = "Bearer {{ BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN }}" },
    local.env == "test" ? { cookie = "{{ AKAMAI_COOKIE }}" } : {}
  )

  request_definition {
    method = "GET"
    url    = "${local.hostname_url_normalized}/v${each.value.version}/connect/userinfo"
  }

  assertion {
    type     = "statusCode"
    operator = "is"
    target   = "200"
  }

  assertion {
    type     = "header"
    operator = "is"
    target   = "application/json"
    property = "content-type"
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.sub"
      operator         = "matches"
      targetvalue      = "^-\\d+$" # a negative number
      elementsoperator = "everyElementMatches"
    }
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.patient"
      operator         = "matches"
      targetvalue      = "^-\\d+$" # a negative number
      elementsoperator = "everyElementMatches"
    }
  }
}

locals {
  insurance_card_versions = ["3"]

  insurance_card_endpoint_tests = [
    for product in setproduct(
      local.insurance_card_versions,
      keys(local.bb_users)
      ) : {
      version = product[0],
      bb_user = { key = product[1], value = local.bb_users[product[1]] }
    }
  ]
}

resource "datadog_synthetics_test" "insurance_card_endpoints" {
  for_each = { for obj in local.insurance_card_endpoint_tests : "${local.app}-${local.env}-v${obj.version}-insurance-card-BBUser${obj.bb_user.key}" => obj }

  name    = each.key
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${each.key} has failed."

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 900
    monitor_name         = "[${upper(local.env)}] [${local.app}] Synthetics — ${each.key}"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  config_variable {
    name    = "BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN"
    type    = "text"
    secure  = true
    pattern = each.value.bb_user.value
  }

  dynamic "config_variable" {
    for_each = local.env == "test" ? [1] : []
    content {
      name    = "AKAMAI_COOKIE"
      type    = "text"
      secure  = true
      pattern = data.aws_ssm_parameter.bb_akamai_aca_token.value
    }
  }

  request_headers = merge(
    { Authorization = "Bearer {{ BBUSER${each.value.bb_user.key}_${upper(local.env)}_ACCESS_TOKEN }}" },
    local.env == "test" ? { cookie = "{{ AKAMAI_COOKIE }}" } : {}
  )

  request_definition {
    method = "GET"
    url    = "${local.hostname_url_normalized}/v${each.value.version}/fhir/Patient/$generate-insurance-card"
  }

  assertion {
    type     = "statusCode"
    operator = "is"
    target   = "200"
  }

  assertion {
    type     = "header"
    operator = "is"
    target   = "application/fhir+json"
    property = "content-type"
  }

  assertion {
    type     = "body"
    operator = "validatesJSONPath"
    targetjsonpath {
      jsonpath         = "$.entry[*].resource.resourceType"
      operator         = "is"
      targetvalue      = "Patient"
      elementsoperator = "atLeastOneElementMatches"
    }
  }
}

locals {
  all_endpoint_tests = [for test in merge(
    datadog_synthetics_test.fhir_endpoints,
    datadog_synthetics_test.userinfo_endpoints,
    datadog_synthetics_test.insurance_card_endpoints,
  ) : { monitor_id = test.monitor_id, name = test.name }]

  composite_groups = [
    for version in local.versions : {
      version  = version,
      test_ids = [for test in local.all_endpoint_tests : test.monitor_id if strcontains(test.name, "v${version}")]
    }
  ]
}

resource "datadog_monitor" "api_endpoints_composite" {
  for_each = { for group in local.composite_groups : "v${group.version}" => group }

  name    = "[${upper(local.env)}] [${local.app}] Synthetics — ${each.key} API Endpoints Composite"
  type    = "composite"
  message = <<-EOT
  One or more synthetics tests against the API endpoints have failed.

  [Contains these tests](https://app.ddog-gov.com/synthetics/tests?query=${urlencode("monitor_id:(${join(" OR ", each.value.test_ids)})")}&from_ts={{eval "last_triggered_at_epoch-${local.monitor_config.synthetics.min_failure_duration}*1000"}}&to_ts={{last_triggered_at_epoch}}&live=false)

  ${module.common_datadog_monitors.notify}
  EOT

  query = join(" || ", each.value.test_ids)

  notify_no_data = true

  require_full_window = false

  tags = module.synthetics.base_tags

  lifecycle {
    precondition {
      condition     = length(each.value.test_ids) <= 10
      error_message = "Datadog only allows 10 monitors in a composite."
    }
  }
}
