terraform {
  required_version = ">= 1.5.0"

  backend "remote" {}

  required_providers {
    infisical = { source = "Infisical/infisical", version = ">= 0.8.0" }
    portainer = { source = "portainer/portainer", version = "~> 1.0" }
  }
}

# Providers
provider "infisical" {
  host = "https://app.infisical.com"
}

provider "portainer" {
  endpoint = local.secrets.portainer_api_url

  # Use username/password auth here so the provider exchanges it for a JWT
  # internally; stack create currently fails on swarm lookups with API-key auth.
  api_user     = "admin"
  api_password = local.secrets.portainer_admin_password
}

# Secrets from Infisical
data "infisical_secrets" "management" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/management"
}

data "infisical_secrets" "management_stack" {
  env_slug     = "prod"
  workspace_id = var.infisical_project_id
  folder_path  = "/stacks/management"
}

locals {
  secrets = {
    portainer_api_url        = data.infisical_secrets.management.secrets["PORTAINER_API_URL"].value
    portainer_admin_password = data.infisical_secrets.management_stack.secrets["PORTAINER_ADMIN_PASSWORD"].value
    portainer_license_key    = try(data.infisical_secrets.management.secrets["PORTAINER_LICENSE_KEY"].value, "")
  }
}

# Variables
variable "infisical_project_id" {
  description = "Infisical workspace/project ID for secret retrieval"
  type        = string
}

variable "portainer_endpoint_id" {
  description = "Portainer environment (endpoint) ID for the Swarm cluster"
  type        = number
  default     = 1
}

variable "repository_url" {
  description = "Git repository URL containing the stack compose files"
  type        = string
  default     = "https://github.com/JoseStud/stacks.git"
}

variable "repository_reference" {
  description = "Git reference Portainer deploys from. The orchestrator's stacks-deploy-ref stage keeps refs/heads/deploy at the trusted STACKS_SHA."
  type        = string
  default     = "refs/heads/deploy"
}

variable "stacks_manifest_path" {
  description = "Optional path to stacks.yaml. Defaults to the stacks submodule checkout at the repository root; put the submodule at the deploy commit before a local plan."
  type        = string
  default     = null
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

# Modules
module "portainer" {
  source               = "../portainer"
  endpoint_id          = var.portainer_endpoint_id
  repository_url       = var.repository_url
  repository_reference = var.repository_reference
  stacks_manifest_path = var.stacks_manifest_path
  infisical_project_id = var.infisical_project_id
  git_username         = var.git_username
  git_password         = var.git_password
  license_key          = local.secrets.portainer_license_key
}

# Outputs
output "portainer_webhook_urls" {
  description = "Map of stack names to their Portainer GitOps webhook URLs"
  value       = module.portainer.webhook_urls
  sensitive   = true
}

output "portainer_stack_ids" {
  description = "Map of stack names to their Portainer stack IDs"
  value       = module.portainer.stack_ids
}
