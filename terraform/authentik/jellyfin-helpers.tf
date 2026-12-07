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
  protocol_provider  = authentik_provider_proxy.jellyfin_helpers.id
  meta_launch_url    = "blank://blank"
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

moved {
  from = authentik_provider_proxy.jellyfin_collections
  to   = authentik_provider_proxy.jellyfin_helpers
}

moved {
  from = authentik_application.jellyfin_collections
  to   = authentik_application.jellyfin_helpers
}

moved {
  from = authentik_outpost_provider_attachment.jellyfin_collections
  to   = authentik_outpost_provider_attachment.jellyfin_helpers
}

moved {
  from = authentik_user.jellyfin_collections_cli
  to   = authentik_user.jellyfin_helpers_cli
}

moved {
  from = authentik_policy_binding.jellyfin_collections_cli_access
  to   = authentik_policy_binding.jellyfin_helpers_cli_access
}

moved {
  from = authentik_policy_binding.jellyfin_collections_admins_access
  to   = authentik_policy_binding.jellyfin_helpers_admins_access
}
