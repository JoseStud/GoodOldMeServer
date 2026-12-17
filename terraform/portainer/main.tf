terraform {
  required_providers {
    portainer = { source = "portainer/portainer", version = "~> 1.0" }
    infisical = { source = "Infisical/infisical", version = ">= 0.8.0" }
  }
}

# ──────────────────────────────────────────────
# Variables
# ──────────────────────────────────────────────

variable "endpoint_id" {
  description = "Portainer environment (endpoint) ID for the Swarm cluster"
  type        = number
  default     = 1
}

variable "repository_url" {
  description = "Git repository URL containing the stack compose files"
  type        = string
}

variable "repository_reference" {
  description = "Git reference Portainer deploys from. refs/heads/deploy is advanced to the trusted STACKS_SHA by the orchestrator's stacks-deploy-ref stage."
  type        = string
  default     = "refs/heads/deploy"
}

variable "stacks_manifest_path" {
  description = "Optional path to stacks.yaml. Defaults to the stacks submodule checkout at the repository root, which portainer-apply pins to STACKS_SHA."
  type        = string
  default     = null
}

variable "infisical_project_id" {
  description = "Infisical project/workspace ID for writing webhook URLs"
  type        = string
}

variable "git_username" {
  description = "Git username for private repository authentication (optional)"
  type        = string
  default     = null
}

variable "git_password" {
  description = "Git password or PAT for private repository authentication (optional)"
  type        = string
  default     = null
  sensitive   = true
}

variable "license_key" {
  description = "Portainer Business Edition license key (optional — leave empty to skip)"
  type        = string
  default     = ""
  sensitive   = true
}

# ──────────────────────────────────────────────
# Stack Definitions
# ──────────────────────────────────────────────

data "infisical_secrets" "infrastructure" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/infrastructure"
}

data "infisical_secrets" "gateway" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/gateway"
}

data "infisical_secrets" "identity" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/identity"
}

data "infisical_secrets" "network" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/network"
}

data "infisical_secrets" "observability" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/observability"
}

data "infisical_secrets" "ai_interface" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/ai-interface"
}

data "infisical_secrets" "uptime" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/uptime"
}

data "infisical_secrets" "congreso" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/congreso"
}

module "stacks_manifest" {
  source = "./stacks-manifest"

  manifest_path   = coalesce(var.stacks_manifest_path, "${path.module}/../../stacks/stacks.yaml")
  env_stack_names = keys(local.portainer_stack_envs)
}

locals {
  # Portainer-managed stacks (name -> compose_path) from the pinned local
  # manifest, after the plan guards in ./stacks-manifest.
  stacks = module.stacks_manifest.stacks

  infrastructure_secrets = { for key, secret in data.infisical_secrets.infrastructure.secrets : key => secret.value }
  gateway_secrets        = { for key, secret in data.infisical_secrets.gateway.secrets : key => secret.value }
  identity_secrets       = { for key, secret in data.infisical_secrets.identity.secrets : key => secret.value }
  network_secrets        = { for key, secret in data.infisical_secrets.network.secrets : key => secret.value }
  observability_secrets  = { for key, secret in data.infisical_secrets.observability.secrets : key => secret.value }
  ai_interface_secrets   = { for key, secret in data.infisical_secrets.ai_interface.secrets : key => secret.value }
  uptime_secrets         = { for key, secret in data.infisical_secrets.uptime.secrets : key => secret.value }
  congreso_secrets       = { for key, secret in data.infisical_secrets.congreso.secrets : key => secret.value }

  portainer_stack_envs = {
    gateway = {
      BASE_DOMAIN             = local.infrastructure_secrets["BASE_DOMAIN"]
      CLOUDFLARE_API_TOKEN    = local.infrastructure_secrets["CLOUDFLARE_API_TOKEN"]
      ACME_EMAIL              = local.gateway_secrets["ACME_EMAIL"]
      DOCKER_SOCKET_PROXY_URL = try(local.gateway_secrets["DOCKER_SOCKET_PROXY_URL"], "")
    }
    auth = {
      BASE_DOMAIN                                    = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ                                             = local.infrastructure_secrets["TZ"]
      AUTHELIA_JWT_SECRET                            = local.identity_secrets["AUTHELIA_JWT_SECRET"]
      AUTHELIA_SESSION_SECRET                        = local.identity_secrets["AUTHELIA_SESSION_SECRET"]
      POSTGRES_PASSWORD                              = local.identity_secrets["POSTGRES_PASSWORD"]
      AUTHELIA_STORAGE_ENCRYPTION_KEY                = local.identity_secrets["AUTHELIA_STORAGE_ENCRYPTION_KEY"]
      AUTHELIA_NOTIFIER_SMTP_USERNAME                = local.identity_secrets["AUTHELIA_NOTIFIER_SMTP_USERNAME"]
      AUTHELIA_NOTIFIER_SMTP_PASSWORD                = local.identity_secrets["AUTHELIA_NOTIFIER_SMTP_PASSWORD"]
      AUTHELIA_NOTIFIER_SMTP_SENDER                  = local.identity_secrets["AUTHELIA_NOTIFIER_SMTP_SENDER"]
      AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET   = local.identity_secrets["AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET"]
      AUTH_OIDC_JWKS_0_KEY                           = local.identity_secrets["AUTHELIA_IDENTITY_PROVIDERS_OIDC_JWKS_0_KEY"]
      AUTH_GRAFANA_OIDC_CLIENT_SECRET_HASH           = local.identity_secrets["AUTHELIA_IDENTITY_PROVIDERS_OIDC_CLIENTS_0_CLIENT_SECRET"]
      AUTH_SESSION_COOKIES_0_DOMAIN                  = local.infrastructure_secrets["BASE_DOMAIN"]
      AUTH_SESSION_COOKIES_0_AUTHELIA_URL            = "https://auth.${local.infrastructure_secrets["BASE_DOMAIN"]}"
      AUTH_SESSION_COOKIES_0_DEFAULT_REDIRECTION_URL = "https://home.${local.infrastructure_secrets["BASE_DOMAIN"]}"
      AUTHELIA_TOTP_ISSUER                           = local.infrastructure_secrets["BASE_DOMAIN"]
    }
    network = {
      BASE_DOMAIN     = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ              = local.infrastructure_secrets["TZ"]
      VW_DB_PASS      = local.network_secrets["VW_DB_PASS"]
      VW_ADMIN_TOKEN  = local.network_secrets["VW_ADMIN_TOKEN"]
      PIHOLE_PASSWORD = local.network_secrets["PIHOLE_PASSWORD"]
    }
    observability = {
      BASE_DOMAIN           = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ                    = local.infrastructure_secrets["TZ"]
      GF_OIDC_CLIENT_ID     = local.observability_secrets["GF_OIDC_CLIENT_ID"]
      GF_OIDC_CLIENT_SECRET = local.observability_secrets["GF_OIDC_CLIENT_SECRET"]
      GF_DB_PASS            = local.observability_secrets["GF_DB_PASS"]
    }
    "ai-interface" = {
      BASE_DOMAIN       = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ                = local.infrastructure_secrets["TZ"]
      ARCH_PC_IP        = try(local.ai_interface_secrets["ARCH_PC_IP"], "")
      OPENWEBUI_DB_PASS = local.ai_interface_secrets["OPENWEBUI_DB_PASS"]
    }
    uptime = {
      BASE_DOMAIN         = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ                  = local.infrastructure_secrets["TZ"]
      UPTIME_KUMA_DB_PASS = local.uptime_secrets["UPTIME_KUMA_DB_PASS"]
    }
    "home-dashboard" = {
      BASE_DOMAIN        = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ                 = local.infrastructure_secrets["TZ"]
      HOME_ASSISTANT_URL = "http://192.168.1.6:8123"
    }
    cloud = {
      BASE_DOMAIN = local.infrastructure_secrets["BASE_DOMAIN"]
      TZ          = local.infrastructure_secrets["TZ"]
    }
    congreso = {
      TZ                  = local.infrastructure_secrets["TZ"]
      CONGRESO_DB_PASS    = local.congreso_secrets["CONGRESO_DB_PASS"]
      CONGRESO_TS_AUTHKEY = local.congreso_secrets["CONGRESO_TS_AUTHKEY"]
    }
  }

  has_git_auth = var.git_username != null && var.git_password != null
}

# ──────────────────────────────────────────────
# Portainer Stacks (Swarm + GitOps)
# ──────────────────────────────────────────────

resource "portainer_stack" "swarm" {
  for_each = local.stacks

  name            = each.key
  deployment_type = "swarm"
  method          = "repository"
  endpoint_id     = var.endpoint_id

  repository_url            = var.repository_url
  repository_reference_name = var.repository_reference
  file_path_in_repository   = each.value

  # GitOps: enable webhook + pull latest images on redeploy
  stack_webhook = true
  pull_image    = true
  force_update  = true

  # Private repository credentials (optional)
  git_repository_authentication = local.has_git_auth
  repository_username           = local.has_git_auth ? var.git_username : null
  repository_password           = local.has_git_auth ? var.git_password : null

  dynamic "env" {
    # lookup() so a stack without an env map surfaces as the stacks_manifest
    # guard's error instead of an index error here.
    for_each = lookup(local.portainer_stack_envs, each.key, {})

    content {
      name  = env.key
      value = env.value
    }
  }
}

# ──────────────────────────────────────────────
# Portainer License (Business Edition)
# ──────────────────────────────────────────────

resource "portainer_licenses" "be" {
  count = var.license_key != "" ? 1 : 0

  key   = var.license_key
  force = true
}

# ──────────────────────────────────────────────
# Infisical — Webhook URLs → /deployments
# ──────────────────────────────────────────────

# Individual webhook URL per stack (e.g. WEBHOOK_URL_GATEWAY, WEBHOOK_URL_AUTH)
resource "infisical_secret" "webhook_url" {
  for_each = portainer_stack.swarm

  name         = "WEBHOOK_URL_${upper(replace(each.key, "-", "_"))}"
  value        = each.value.webhook_url
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/deployments"
}

# Combined comma-separated list for portainer-webhook.sh compatibility
resource "infisical_secret" "webhook_urls_combined" {
  name         = "PORTAINER_WEBHOOK_URLS"
  value        = join(",", [for name, stack in portainer_stack.swarm : stack.webhook_url])
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/deployments"
}

# ──────────────────────────────────────────────
# Outputs
# ──────────────────────────────────────────────

output "webhook_urls" {
  description = "Map of stack names to their GitOps webhook URLs"
  value       = { for name, stack in portainer_stack.swarm : name => stack.webhook_url }
  sensitive   = true
}

output "stack_ids" {
  description = "Map of stack names to their Portainer stack IDs"
  value       = { for name, stack in portainer_stack.swarm : name => stack.id }
}
