resource "authentik_provider_proxy" "hass_code" {
  name                         = "hass-code-proxy"
  access_token_validity        = var.access_token_validity
  authorization_flow           = data.authentik_flow.default_authorization_flow.id
  invalidation_flow            = data.authentik_flow.default_invalidation_flow.id
  external_host                = "https://hass-code.${var.domain}"
  internal_host_ssl_validation = true
  mode                         = "forward_single"
  intercept_header_auth        = true
}

resource "authentik_application" "hass_code" {
  name               = "Home Assistant Code"
  slug               = "hass-code"
  group              = "Home Automation"
  protocol_provider  = authentik_provider_proxy.hass_code.id
  meta_icon          = "https://raw.githubusercontent.com/npawelek/home-ops/main/terraform/authentik/icons/home-assistant-code.svg"
  meta_launch_url    = "https://hass-code.${var.domain}"
  policy_engine_mode = "any"
}

resource "authentik_outpost_provider_attachment" "hass_code" {
  outpost           = data.authentik_outpost.embedded.id
  protocol_provider = authentik_provider_proxy.hass_code.id
}

resource "authentik_policy_binding" "hass_code_admins_access" {
  target = authentik_application.hass_code.uuid
  group  = data.authentik_group.authentik_admins.id
  order  = 0
}
