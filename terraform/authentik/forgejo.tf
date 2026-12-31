resource "authentik_provider_oauth2" "forgejo" {
  name               = "forgejo-oauth"
  client_id          = "forgejo"
  authorization_flow = data.authentik_flow.default_authorization_flow.id
  invalidation_flow  = data.authentik_flow.default_invalidation_flow.id
  property_mappings = [
    data.authentik_property_mapping_provider_scope.scope_openid.id,
    data.authentik_property_mapping_provider_scope.scope_profile.id,
    data.authentik_property_mapping_provider_scope.scope_email.id,
  ]
  allowed_redirect_uris = [
    {
      matching_mode     = "strict"
      redirect_uri_type = "authorization"
      url               = "https://forgejo.${var.domain}/user/oauth2/authentik/callback"
    }
  ]
  signing_key                = data.authentik_certificate_key_pair.default.id
  access_token_validity      = var.access_token_validity
  refresh_token_validity     = var.refresh_token_validity
  client_type                = "confidential"
  include_claims_in_id_token = true
  grant_types = [
    "authorization_code",
    "refresh_token",
  ]
}

resource "authentik_application" "forgejo" {
  name               = "Forgejo"
  slug               = "forgejo"
  group              = "Development"
  protocol_provider  = authentik_provider_oauth2.forgejo.id
  meta_icon          = "https://raw.githubusercontent.com/npawelek/home-ops/main/terraform/authentik/icons/forgejo.svg"
  meta_launch_url    = "https://forgejo.${var.domain}"
  policy_engine_mode = "any"
}

resource "authentik_policy_binding" "forgejo_admins_access" {
  target = authentik_application.forgejo.uuid
  group  = data.authentik_group.authentik_admins.id
  order  = 0
}

resource "authentik_group" "forgejo_users" {
  name         = "forgejo-users"
  is_superuser = false
}

resource "authentik_policy_binding" "forgejo_users_access" {
  target = authentik_application.forgejo.uuid
  group  = authentik_group.forgejo_users.id
  order  = 1
}
