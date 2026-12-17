#!/usr/bin/env bash

# Move refs/heads/deploy in the stacks repo to the trusted STACKS_SHA.
#
# Every Portainer stack deploys from refs/heads/deploy, so this is the step
# that releases a trusted stacks commit to Portainer webhooks. The write uses
# a GitHub App installation token minted from the App credentials stored in
# Infisical /management (STACKS_DEPLOY_APP_ID, STACKS_DEPLOY_APP_PRIVATE_KEY).
#
# The repo is public and so are its Actions logs: print only SHAs, HTTP
# statuses and GitHub's `message` field. Never print response bodies,
# headers, the private key, the JWT or the installation token.

set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <STACKS_SHA>"
  exit 1
fi

STACKS_SHA="$1"
STACKS_REPO_OWNER="${STACKS_REPO_OWNER:-JoseStud}"
STACKS_REPO_NAME="${STACKS_REPO_NAME:-stacks}"
GITHUB_API_URL="${GITHUB_API_URL:-https://api.github.com}"
DEPLOY_REF="heads/deploy"

# shellcheck source=SCRIPTDIR/../lib/workflow_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../lib/workflow_common.sh"

SHADOW_MODE="$(to_bool "${SHADOW_MODE:-false}")"

if ! is_valid_sha "${STACKS_SHA}"; then
  echo "Invalid STACKS_SHA '${STACKS_SHA}'. Expected a 40-character lowercase hexadecimal commit SHA."
  exit 1
fi

require_command curl
require_command jq
require_command openssl

: "${INFISICAL_PROJECT_ID:?INFISICAL_PROJECT_ID is required}"
if [[ -z "${INFISICAL_TOKEN:-}" && -z "${INFISICAL_MACHINE_IDENTITY_ID:-}" ]]; then
  echo "Either INFISICAL_TOKEN or INFISICAL_MACHINE_IDENTITY_ID (OIDC) is required" >&2
  exit 1
fi
# Same CI identity as portainer_apply.sh (service token, else GitHub OIDC),
# which already reads /management. The node-side agent identity never does.
if [[ -z "${INFISICAL_TOKEN:-}" ]]; then
  INFISICAL_TOKEN="$(get_infisical_oidc_token)"
  export INFISICAL_TOKEN
fi

repo_api="${GITHUB_API_URL%/}/repos/${STACKS_REPO_OWNER}/${STACKS_REPO_NAME}"

# ── GitHub API helper ──────────────────────────────────────────────────────
# Sets API_STATUS and API_BODY. The bearer credential goes to curl on stdin
# (--config -), so it never appears in argv or in any output.
API_STATUS=""
API_BODY=""
github_api() {
  local method="$1" url="$2" bearer="$3" data="${4:-}"
  local body_file
  body_file="$(mktemp)"

  local -a args=(
    --silent --show-error
    --request "${method}"
    --output "${body_file}"
    --write-out "%{http_code}"
    --header "Accept: application/vnd.github+json"
    --header "X-GitHub-Api-Version: 2022-11-28"
    --config -
  )
  if [[ -n "${data}" ]]; then
    args+=(--header "Content-Type: application/json" --data "${data}")
  fi

  API_STATUS="$(printf 'header = "Authorization: Bearer %s"\n' "${bearer}" | curl "${args[@]}" "${url}" 2>/dev/null)" || true
  [[ "${API_STATUS}" =~ ^[0-9]{3}$ ]] || API_STATUS="000"
  API_BODY="$(cat "${body_file}")"
  rm -f "${body_file}"
}

api_message() {
  jq -r 'if type == "object" then (.message // "") else "" end' <<<"${API_BODY}" 2>/dev/null || true
}

fail_api() {
  local context="$1"
  local message
  if [[ "${API_STATUS}" == "000" ]]; then
    echo "GitHub API request failed (no HTTP response) while ${context}." >&2
    exit 1
  fi
  message="$(api_message)"
  echo "GitHub API ${API_STATUS} while ${context}${message:+: ${message}}." >&2
  exit 1
}

base64url() {
  openssl base64 -A | tr '+/' '-_' | tr -d '='
}

# ── 1. Credential from Infisical ───────────────────────────────────────────
app_id="$(fetch_infisical_secret /management STACKS_DEPLOY_APP_ID)"
app_private_key="$(fetch_infisical_secret /management STACKS_DEPLOY_APP_PRIVATE_KEY)"
missing=()
[[ -n "${app_id}" ]] || missing+=("STACKS_DEPLOY_APP_ID")
[[ -n "${app_private_key}" ]] || missing+=("STACKS_DEPLOY_APP_PRIVATE_KEY")
if (( ${#missing[@]} > 0 )); then
  echo "Missing required secret(s) in /management: ${missing[*]}" >&2
  exit 1
fi
if [[ ! "${app_id}" =~ ^[A-Za-z0-9.]+$ ]]; then
  echo "STACKS_DEPLOY_APP_ID in /management must be the GitHub App ID or client ID." >&2
  exit 1
fi

key_file="$(mktemp)"
trap 'shred -u "${key_file}" 2>/dev/null || rm -f "${key_file}"' EXIT
chmod 600 "${key_file}"
printf '%s\n' "${app_private_key}" > "${key_file}"
unset app_private_key

# ── 2. App JWT (RS256, 10 minutes, iat backdated for clock skew) ───────────
now="$(date +%s)"
jwt_header="$(printf '%s' '{"alg":"RS256","typ":"JWT"}' | base64url)"
jwt_payload="$(jq -nc --arg iss "${app_id}" --argjson now "${now}" \
  '{iat: ($now - 60), exp: ($now + 540), iss: $iss}' | base64url)"
if ! jwt_signature="$(printf '%s.%s' "${jwt_header}" "${jwt_payload}" \
  | openssl dgst -sha256 -sign "${key_file}" -binary 2>/dev/null | base64url)" \
  || [[ -z "${jwt_signature}" ]]; then
  echo "Failed to sign the GitHub App JWT; check STACKS_DEPLOY_APP_PRIVATE_KEY in /management." >&2
  exit 1
fi
app_jwt="${jwt_header}.${jwt_payload}.${jwt_signature}"

# ── 3. Installation token narrowed to this repo and contents:write ────────
github_api GET "${repo_api}/installation" "${app_jwt}"
[[ "${API_STATUS}" == "200" ]] || fail_api "resolving the GitHub App installation on ${STACKS_REPO_OWNER}/${STACKS_REPO_NAME}"
installation_id="$(jq -r '.id // empty' <<<"${API_BODY}")"
if [[ ! "${installation_id}" =~ ^[0-9]+$ ]]; then
  echo "GitHub App installation on ${STACKS_REPO_OWNER}/${STACKS_REPO_NAME} has no usable id." >&2
  exit 1
fi

token_request="$(jq -nc --arg repo "${STACKS_REPO_NAME}" \
  '{repositories: [$repo], permissions: {contents: "write"}}')"
github_api POST "${GITHUB_API_URL%/}/app/installations/${installation_id}/access_tokens" "${app_jwt}" "${token_request}"
[[ "${API_STATUS}" == "201" ]] || fail_api "minting an installation token"
install_token="$(jq -r '.token // empty' <<<"${API_BODY}")"
API_BODY=""
unset app_jwt
if [[ -z "${install_token}" ]]; then
  echo "GitHub returned no installation token." >&2
  exit 1
fi

# ── 4. Current ref ─────────────────────────────────────────────────────────
read_deploy_ref() {
  github_api GET "${repo_api}/git/ref/${DEPLOY_REF}" "${install_token}"
  case "${API_STATUS}" in
    200) jq -r '.object.sha // empty' <<<"${API_BODY}" ;;
    404) printf '' ;;
    *) fail_api "reading refs/${DEPLOY_REF}" ;;
  esac
}

current_sha="$(read_deploy_ref)"

if [[ "${current_sha}" == "${STACKS_SHA}" ]]; then
  echo "refs/${DEPLOY_REF} is already at ${STACKS_SHA}."
  exit 0
fi

if [[ "${SHADOW_MODE}" == "true" ]]; then
  echo "SHADOW_MODE=true: would move refs/${DEPLOY_REF}: ${current_sha:-<absent>} -> ${STACKS_SHA}. Skipping the write."
  exit 0
fi

# ── 5. Write: create, or force-move (a gitlink revert moves it backwards) ──
if [[ -z "${current_sha}" ]]; then
  github_api POST "${repo_api}/git/refs" "${install_token}" \
    "$(jq -nc --arg ref "refs/${DEPLOY_REF}" --arg sha "${STACKS_SHA}" '{ref: $ref, sha: $sha}')"
  [[ "${API_STATUS}" == "201" ]] || fail_api "creating refs/${DEPLOY_REF} at ${STACKS_SHA}"
else
  github_api PATCH "${repo_api}/git/refs/${DEPLOY_REF}" "${install_token}" \
    "$(jq -nc --arg sha "${STACKS_SHA}" '{sha: $sha, force: true}')"
  [[ "${API_STATUS}" == "200" ]] || fail_api "moving refs/${DEPLOY_REF} to ${STACKS_SHA}"
fi

# ── 6. Read back ───────────────────────────────────────────────────────────
readback_sha="$(read_deploy_ref)"
if [[ "${readback_sha}" != "${STACKS_SHA}" ]]; then
  echo "refs/${DEPLOY_REF} reads back as ${readback_sha:-<absent>}, expected ${STACKS_SHA}." >&2
  exit 1
fi

if [[ -z "${current_sha}" ]]; then
  echo "refs/${DEPLOY_REF}: created at ${STACKS_SHA}"
else
  echo "refs/${DEPLOY_REF}: ${current_sha} -> ${STACKS_SHA}"
fi
