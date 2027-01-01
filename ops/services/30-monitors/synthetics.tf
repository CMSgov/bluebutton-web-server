locals {
  _hostname_url           = nonsensitive(data.aws_ssm_parameter.hostname_url.value)
  hostname_url_normalized = "%{if !startswith(local._hostname_url, "https://")}https://%{endif}${trimsuffix(local._hostname_url, "/")}"
}

module "synthetics" {
  source = "github.com/CMSgov/cdap/terraform/modules/datadog_synthetics?ref=0f7e599e742d5540a7a3a22b7706fe25900598a0"

  app = local.app
  env = local.env

  notify               = module.common_datadog_monitors.notify
  enabled              = local.monitor_config.enabled.synthetics
  min_failure_duration = local.monitor_config.synthetics.min_failure_duration

  tests = []
}

resource "datadog_synthetics_test" "homepage_uptime" {
  name    = "${local.app}-${local.env}-api-homepage-uptime"
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${local.app}-${local.env}-api-homepage-uptime has failed. ${module.common_datadog_monitors.notify}"

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 300
    monitor_name         = "[${upper(local.env)}] [${local.app}] Synthetics — api-homepage-uptime"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  dynamic "config_variable" {
    for_each = local.env == "test" ? [1] : []
    content {
      name    = "AKAMAI_COOKIE"
      type    = "text"
      secure  = true
      pattern = data.aws_ssm_parameter.bb_akamai_aca_token.value
    }
  }

  request_headers = local.env == "test" ? {
    cookie = "{{ AKAMAI_COOKIE }}"
  } : {}

  request_definition {
    method = "GET"
    url    = local.hostname_url_normalized
  }

  assertion {
    type     = "statusCode"
    operator = "is"
    target   = "200"
  }

  assertion {
    type     = "header"
    operator = "is"
    target   = "text/html; charset=utf-8"
    property = "content-type"
  }
}

locals {
  health_endpoints = [for p in [
    "",
    "/external",
    "/external_v2",
    "/sls",
    "/db",
    "/bfd",
    "/bfd_v2",
  ] : "/health${p}"]
}

resource "datadog_synthetics_test" "health" {
  for_each = toset(local.health_endpoints)

  name    = "${local.app}-${local.env}-${each.key}"
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${local.app}-${local.env}-${each.key} has failed. ${module.common_datadog_monitors.notify}"

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 300
    monitor_name         = "[${upper(local.env)}] [${local.app}] Synthetics — ${each.key}"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  config_variable {
    name    = "AKAMAI_COOKIE"
    type    = "text"
    secure  = true
    pattern = data.aws_ssm_parameter.bb_akamai_aca_token.value
  }

  request_headers = {
    cookie = "{{ AKAMAI_COOKIE }}"
  }

  request_definition {
    method = "GET"
    url    = "${local.hostname_url_normalized}${each.key}"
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
    operator = "is"
    target   = "{\"message\":\"all's well\"}"
  }
}

locals {
  static_site_envs = {
    "test" : "https://test.static.bluebutton.cms.gov/",
    "staging" : "https://staging.bluebutton.cms.gov/",
    "prod" : "https://bluebutton.cms.gov/"
  }
}

resource "datadog_synthetics_test" "static_site_uptime" {
  # Static site environments are kinda separate from API environments, the important
  # thing is to create the monitors once for each static site env
  for_each = local.env == "prod" ? local.static_site_envs : {}

  name    = "${local.app}-${each.key}-static-site-uptime"
  type    = "api"
  subtype = "http"
  status  = "live"
  message = "Synthetics test ${local.app}-${each.key}-static-site-uptime has failed. ${module.common_datadog_monitors.notify}"

  locations = module.synthetics.non_private_location_ids

  options_list {
    tick_every           = 300
    monitor_name         = "[${upper(each.key)}] [${local.app}] Synthetics — static-site-uptime"
    min_failure_duration = local.monitor_config.synthetics.min_failure_duration
  }

  tags = module.synthetics.base_tags

  dynamic "config_variable" {
    for_each = each.key == "prod" ? [] : [1]
    content {
      name    = "AKAMAI_COOKIE"
      type    = "text"
      secure  = true
      pattern = each.key == "test" ? data.aws_ssm_parameter.static_site_akamai_aca_token_test[0].value : data.aws_ssm_parameter.static_site_akamai_aca_token_staging[0].value

    }
  }

  request_headers = each.key == "prod" ? {} : { cookie = "{{ AKAMAI_COOKIE }}" }

  request_definition {
    method = "GET"
    url    = each.value
  }

  assertion {
    type     = "statusCode"
    operator = "is"
    target   = "200"
  }

  assertion {
    type     = "header"
    operator = "is"
    target   = "text/html"
    property = "content-type"
  }
}
