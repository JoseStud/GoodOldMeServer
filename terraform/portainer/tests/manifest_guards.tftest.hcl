# Manifest plan guards (stack-deployment "Manifest Plan Guards").
#
# Run with:
#   terraform -chdir=terraform/portainer init -backend=false
#   terraform -chdir=terraform/portainer test
#
# The runs target ./stacks-manifest, which holds the manifest read and the
# guards and needs no provider. The parent module cannot be planned under
# test: Terraform's mock providers always return an empty map for nested-map
# attributes such as infisical_secrets.secrets, so its env maps cannot be fed.
#
# Runs share state in order: the first run applies the current manifest, so
# every later plan starts from the 9 stacks production has.

variables {
  # Mirrors keys(local.portainer_stack_envs) in ../main.tf.
  env_stack_names = [
    "gateway",
    "auth",
    "network",
    "observability",
    "ai-interface",
    "uptime",
    "home-dashboard",
    "cloud",
    "congreso",
  ]
}

run "current_manifest" {
  command = apply

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/current.yaml"
  }

  assert {
    condition     = length(output.stacks) == 9 && output.stacks["congreso"] == "congreso/docker-compose.yml"
    error_message = "The current manifest must yield the 9 Portainer-managed stacks, congreso included."
  }

  assert {
    condition     = !contains(keys(output.stacks), "management")
    error_message = "The Ansible-owned management stack must not be Portainer-managed."
  }
}

run "not_found_body" {
  command = plan

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/not-found.yaml"
  }

  expect_failures = [terraform_data.stacks_manifest_guard]
}

run "manifest_version_2" {
  command = plan

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/version-2.yaml"
  }

  expect_failures = [terraform_data.stacks_manifest_guard]
}

run "blank_compose_path" {
  command = plan

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/blank-compose-path.yaml"
  }

  expect_failures = [terraform_data.stacks_manifest_guard]
}

run "missing_env_map" {
  command = plan

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/missing-env-map.yaml"
  }

  expect_failures = [terraform_data.stacks_manifest_guard]
}

run "one_stack_removed" {
  command = plan

  module {
    source = "./stacks-manifest"
  }

  variables {
    manifest_path = "tests/fixtures/one-stack-removed.yaml"
  }

  # output.stacks is the for_each of portainer_stack.swarm and, through it,
  # infisical_secret.webhook_url. Losing only "cloud" from the 9 applied above
  # is exactly one portainer_stack and one WEBHOOK_URL_CLOUD destroy.
  assert {
    condition     = length(output.stacks) == 8 && !contains(keys(output.stacks), "cloud")
    error_message = "Removing one stack must leave the other 8 planned."
  }
}
