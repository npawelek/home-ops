terraform {
  required_providers {
    grafana = {
      source  = "grafana/grafana"
      version = "5.1.0"
    }
  }
}

provider "grafana" {
  url  = var.grafana_url
  auth = var.grafana_auth
}
