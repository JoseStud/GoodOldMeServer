#!/usr/bin/env bash

# Operator-run break-glass tool for public SSH to the OCI workers; the
# orchestrator never invokes it (automated SSH goes over Tailscale only).
# See "SSH break-glass" in docs/network-architecture.md.
# Usage (dry run first):
#   SHADOW_MODE=true BREAK_GLASS_POLICY_JSON='{"oci_ssh":{"enabled":true,"source_ranges":["<operator IPv4>/32"]}}' \
#     bash .github/scripts/stages/network_policy_sync.sh
# Writing the TFC variable opens nothing by itself: queue and confirm an infra
# run afterwards. Close the window with network_policy_revoke_ssh.sh.

set -euo pipefail

source .github/scripts/lib/workflow_common.sh

SHADOW_MODE="$(to_bool "${SHADOW_MODE:-false}")"

setup_infisical

policy_json="$({
  BREAK_GLASS_POLICY_JSON="${BREAK_GLASS_POLICY_JSON:-}" \
  BREAK_GLASS_POLICY_FILE="${BREAK_GLASS_POLICY_FILE:-}" \
  .github/scripts/network/build_network_access_policy.sh
} | tail -n1)"

if [[ -z "${policy_json}" ]]; then
  echo "Failed to build network_access_policy JSON."
  exit 1
fi

if [[ "${SHADOW_MODE}" == "true" ]]; then
  echo "SHADOW_MODE=true: skipping sync_network_access_policy.sh mutation steps."
  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    echo "network_access_policy_json=${policy_json}" >> "${GITHUB_OUTPUT}"
  fi
  exit 0
fi

NETWORK_ACCESS_POLICY_JSON="${policy_json}" \
  .github/scripts/network/sync_network_access_policy.sh
