resource "authentik_provider_proxy" "jellyfin_helpers" {
  name                         = "jellyfin-helpers-proxy"
  access_token_validity        = var.access_token_validity
  authorization_flow           = data.authentik_flow.default_authorization_flow.id
  invalidation_flow            = data.authentik_flow.default_invalidation_flow.id
  external_host                = "https://jellyfin-helpers.${var.domain}"
  internal_host_ssl_validation = true
  mode                         = "forward_single"
  intercept_header_auth        = true
}

resource "authentik_application" "jellyfin_helpers" {
  name               = "Jellyfin Helpers"
  slug               = "jellyfin-helpers"
  group              = "Media"
  protocol_provider  = authentik_provider_proxy.jellyfin_helpers.id
  meta_icon          = "https://raw.githubusercontent.com/npawelek/home-ops/main/terraform/authentik/icons/jellyfin-helpers.svg"
  meta_launch_url    = "https://jellyfin-helpers.${var.domain}"
  policy_engine_mode = "any"
}

resource "authentik_outpost_provider_attachment" "jellyfin_helpers" {
  outpost           = data.authentik_outpost.embedded.id
  protocol_provider = authentik_provider_proxy.jellyfin_helpers.id
}

resource "authentik_user" "jellyfin_helpers_cli" {
  username = "jellyfin-helpers-cli"
  name     = "Jellyfin Helpers CLI"
  path     = "service-accounts"
  type     = "service_account"
}

resource "authentik_policy_binding" "jellyfin_helpers_cli_access" {
  target = authentik_application.jellyfin_helpers.uuid
  user   = authentik_user.jellyfin_helpers_cli.id
  order  = 0
}

resource "authentik_policy_binding" "jellyfin_helpers_admins_access" {
  target = authentik_application.jellyfin_helpers.uuid
  group  = data.authentik_group.authentik_admins.id
  order  = 1
}
