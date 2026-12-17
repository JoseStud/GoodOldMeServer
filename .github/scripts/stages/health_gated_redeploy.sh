#!/usr/bin/env bash

set -euo pipefail

source .github/scripts/lib/workflow_common.sh

: "${INFISICAL_PROJECT_ID:?INFISICAL_PROJECT_ID is required}"

checkout_stacks_sha "${STACKS_SHA:-}"
setup_infisical

exit_if_shadow_mode "SHADOW_MODE=true: skipping webhook trigger mutations."

# Every Portainer stack deploys from refs/heads/deploy. Refuse to fire any
# webhook unless that ref is the trusted SHA this run verified: a skipped or
# failed stacks-deploy-ref, or a ref moved by hand, would otherwise redeploy
# whatever commit it points to. The stacks repo is public, so the read is
# unauthenticated.
if [[ -z "${STACKS_SHA:-}" ]]; then
  echo "STACKS_SHA is empty; cannot confirm what refs/heads/deploy should be. Refusing to trigger redeploys." >&2
  exit 1
fi

stacks_repo_url="${STACKS_REPO_URL:-https://github.com/${STACKS_REPO_OWNER:-JoseStud}/${STACKS_REPO_NAME:-stacks}}"
if ! deploy_ref_line="$(git ls-remote "${stacks_repo_url}" refs/heads/deploy)"; then
  echo "Failed to read refs/heads/deploy from ${stacks_repo_url}; refusing to trigger redeploys." >&2
  exit 1
fi
deploy_ref_sha="${deploy_ref_line%%[[:space:]]*}"
if [[ "${deploy_ref_sha}" != "${STACKS_SHA}" ]]; then
  echo "refs/heads/deploy is at ${deploy_ref_sha:-<missing>}, expected ${STACKS_SHA}." >&2
  exit 1
fi
echo "refs/heads/deploy is at ${STACKS_SHA}."

# trigger_webhooks_with_gates.sh renders healthcheck_url templates (e.g.
# "https://gateway-health.{{ .Env.BASE_DOMAIN }}/healthz") via gomplate,
# which needs BASE_DOMAIN as a plain env var — it lives under /infrastructure,
# not /deployments (where the WEBHOOK_URL_* secrets are), so fetch it
# separately and export it into the wrapped command's environment.
# Assign before export: `export VAR="$(...)"` masks a failed fetch under
# `set -e`, and an empty value would only surface later as unreachable
# health-check URLs after webhooks had already fired.
BASE_DOMAIN="$(fetch_infisical_secret /infrastructure BASE_DOMAIN)"
if [[ -z "${BASE_DOMAIN}" ]]; then
  echo "BASE_DOMAIN is missing in Infisical /infrastructure; refusing to trigger redeploys." >&2
  exit 1
fi
export BASE_DOMAIN

infisical run --projectId="${INFISICAL_PROJECT_ID}" --env=prod --path=/deployments -- bash -lc '
  .github/scripts/stacks/trigger_webhooks_with_gates.sh stacks/stacks.yaml
'
