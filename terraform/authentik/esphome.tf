resource "authentik_provider_proxy" "esphome" {
  name                         = "esphome-proxy"
  access_token_validity        = var.access_token_validity
  authorization_flow           = data.authentik_flow.default_authorization_flow.id
  invalidation_flow            = data.authentik_flow.default_invalidation_flow.id
  external_host                = "https://esphome.${var.domain}"
  internal_host_ssl_validation = true
  mode                         = "forward_single"
  intercept_header_auth        = true
}

resource "authentik_application" "esphome" {
  name               = "ESPHome"
  slug               = "esphome"
  group              = "Home Automation"
  protocol_provider  = authentik_provider_proxy.esphome.id
  meta_icon          = "https://raw.githubusercontent.com/npawelek/home-ops/main/terraform/authentik/icons/esphome.svg"
  meta_launch_url    = "https://esphome.${var.domain}"
  policy_engine_mode = "any"
}

resource "authentik_outpost_provider_attachment" "esphome" {
  outpost           = data.authentik_outpost.embedded.id
  protocol_provider = authentik_provider_proxy.esphome.id
}

resource "authentik_policy_binding" "esphome_admins_access" {
  target = authentik_application.esphome.uuid
  group  = data.authentik_group.authentik_admins.id
  order  = 0
}

resource "authentik_user" "esphome_mcp" {
  username = "esphome-mcp"
  name     = "ESPHome MCP"
  path     = "service-accounts"
  type     = "service_account"
}

resource "authentik_policy_binding" "esphome_mcp_access" {
  target = authentik_application.esphome.uuid
  user   = authentik_user.esphome_mcp.id
  order  = 1
}

resource "authentik_user" "esphome_gateway" {
  username = "esphome-gateway"
  name     = "ESPHome Gateway"
  path     = "service-accounts"
  type     = "service_account"
}

resource "authentik_policy_binding" "esphome_gateway_access" {
  target = authentik_application.esphome.uuid
  user   = authentik_user.esphome_gateway.id
  order  = 2
}
