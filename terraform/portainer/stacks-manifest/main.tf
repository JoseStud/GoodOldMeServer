# Reads stacks.yaml from the local stacks checkout and enforces the manifest
# plan guards. It has no providers, so the guards can be tested on their own
# (terraform/portainer/tests/manifest_guards.tftest.hcl).

variable "manifest_path" {
  description = "Path to stacks.yaml in the local stacks checkout"
  type        = string
}

variable "env_stack_names" {
  description = "Stack names that have an env map in the parent module's local.portainer_stack_envs"
  type        = set(string)
}

locals {
  # Read from disk, never over HTTP: the file is exactly the trusted bytes
  # portainer-apply checked out at STACKS_SHA. A missing or unparsable file
  # fails the plan.
  manifest      = yamldecode(file(var.manifest_path))
  stack_entries = try(local.manifest.stacks, {})

  # Map of stack name -> compose file path for Portainer-managed stacks only.
  stacks = {
    for name, cfg in local.stack_entries :
    name => try(cfg.compose_path, "")
    if try(cfg.portainer_managed, false)
  }
}

# Hard manifest guards. They sit on an object that always exists, so they are
# evaluated even when the managed set is empty (portainer_stack.swarm then has
# no instances whose conditions could run). A failing precondition errors the
# plan, so no saved plan is written and nothing is destroyed or applied.
resource "terraform_data" "stacks_manifest_guard" {
  lifecycle {
    precondition {
      condition     = try(local.manifest.version, 0) == 1
      error_message = "stacks.yaml must define version: 1."
    }

    precondition {
      condition     = length(local.stacks) > 0
      error_message = "stacks.yaml defines no portainer_managed stacks."
    }

    precondition {
      condition = alltrue([
        for name, compose_path in local.stacks :
        trimspace(compose_path) != ""
      ])
      error_message = "All portainer_managed stacks in stacks.yaml must define a non-empty compose_path."
    }

    precondition {
      condition = alltrue([
        for name in keys(local.stacks) :
        contains(var.env_stack_names, name)
      ])
      error_message = "Every Portainer-managed stack in stacks.yaml must have a corresponding env map in local.portainer_stack_envs."
    }
  }
}

output "stacks" {
  description = "Map of Portainer-managed stack name to compose_path"
  value       = local.stacks
}
