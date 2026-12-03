#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${SCRIPT_DIR}/dev.env"
EXAMPLE_ENV_FILE="${SCRIPT_DIR}/dev.env.example"
UA="Mozilla/5.0 (Macintosh) bob-ide/1.0 Electron/28.0.0 Safari/537.36"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Error: ${ENV_FILE} not found." >&2
  echo "Copy ${EXAMPLE_ENV_FILE} to ${ENV_FILE} and fill in your secrets first." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

BOB_API_BASE="${IBM_BOB_BASE_URL:-https://api.us-east.bob.ibm.com}"
BOB_API_BASE="${BOB_API_BASE%/}"

# Auto-detect IBM Bob instance/team IDs via /admin/v1/profile if not set in dev.env.
if [[ -n "${IBM_BOB_API_KEY:-}" ]] && { [[ -z "${IBM_BOB_INSTANCE_ID:-}" ]] || [[ -z "${IBM_BOB_TEAM_ID:-}" ]]; }; then
  PROFILE="$(curl -fsS \
    -H "Authorization: apikey ${IBM_BOB_API_KEY}" \
    -H "User-Agent: ${UA}" \
    "${BOB_API_BASE}/admin/v1/profile" 2>/dev/null || true)"
  if [[ -n "${PROFILE}" ]]; then
    if [[ -z "${IBM_BOB_INSTANCE_ID:-}" ]]; then
      export IBM_BOB_INSTANCE_ID="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("instances") or [{}])[0].get("instance_id",""))' <<< "${PROFILE}")"
    fi
    if [[ -z "${IBM_BOB_TEAM_ID:-}" ]]; then
      export IBM_BOB_TEAM_ID="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print((((d.get("instances") or [{}])[0].get("teams") or [{}])[0]).get("id",""))' <<< "${PROFILE}")"
    fi
  fi
fi

DEFAULT_TASK='You are an engineer of this product, write a program which print "Hello, I am goapp!". Also write tests and call it in verify stage. Raise pr when done'
TASK="${1:-${DEFAULT_TASK}}"

AGENT_BIN="${REPO_ROOT}/.venv/bin/k8s-coding-agent"
if [[ ! -x "${AGENT_BIN}" ]]; then
  AGENT_BIN="$(command -v k8s-coding-agent)"
fi

exec "${AGENT_BIN}" run \
  --config "${SCRIPT_DIR}/agent.yaml" \
  --task "${TASK}"
