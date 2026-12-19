resource "authentik_provider_proxy" "esphome_code" {
  name                         = "esphome-code-proxy"
  access_token_validity        = var.access_token_validity
  authorization_flow           = data.authentik_flow.default_authorization_flow.id
  invalidation_flow            = data.authentik_flow.default_invalidation_flow.id
  external_host                = "https://esphome-code.${var.domain}"
  internal_host_ssl_validation = true
  mode                         = "forward_single"
  intercept_header_auth        = true
}

resource "authentik_application" "esphome_code" {
  name               = "ESPHome Code"
  slug               = "esphome-code"
  group              = "Home Automation"
  protocol_provider  = authentik_provider_proxy.esphome_code.id
  meta_icon          = "https://raw.githubusercontent.com/npawelek/home-ops/main/terraform/authentik/icons/esphome-code.svg"
  meta_launch_url    = "https://esphome-code.${var.domain}"
  policy_engine_mode = "any"
}

resource "authentik_outpost_provider_attachment" "esphome_code" {
  outpost           = data.authentik_outpost.embedded.id
  protocol_provider = authentik_provider_proxy.esphome_code.id
}

resource "authentik_policy_binding" "esphome_code_admins_access" {
  target = authentik_application.esphome_code.uuid
  group  = data.authentik_group.authentik_admins.id
  order  = 0
}
