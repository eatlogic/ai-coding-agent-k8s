#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-ai-coding-agent}"

if ! command -v kind >/dev/null 2>&1; then
  echo "Error: 'kind' is required but not found in PATH." >&2
  exit 1
fi

if kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  echo "Deleting kind cluster '${CLUSTER_NAME}'..."
  kind delete cluster --name "${CLUSTER_NAME}"
  echo "Kind cluster '${CLUSTER_NAME}' deleted."
else
  echo "Kind cluster '${CLUSTER_NAME}' does not exist."
fi
