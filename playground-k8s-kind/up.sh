#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

CLUSTER_NAME="${CLUSTER_NAME:-ai-coding-agent}"
KUBE_CONTEXT="kind-${CLUSTER_NAME}"
AGENT_IMAGE="${AGENT_IMAGE:-ghcr.io/eatlogic/ai-coding-agent-k8s:latest}"
SANDBOX_IMAGE="${SANDBOX_IMAGE:-ghcr.io/eatlogic/coding-sandbox-go:latest}"
AGENT_SANDBOX_MANIFEST="${AGENT_SANDBOX_MANIFEST:-https://github.com/kubernetes-sigs/agent-sandbox/releases/latest/download/sandbox.yaml}"

for cmd in docker kubectl kind; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: '${cmd}' is required but not found in PATH." >&2
    exit 1
  fi
done

if ! docker info >/dev/null 2>&1; then
  echo "Error: Docker daemon is not running." >&2
  exit 1
fi

if kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  echo "Kind cluster '${CLUSTER_NAME}' already exists."
else
  echo "Creating kind cluster '${CLUSTER_NAME}'..."
  kind create cluster --name "${CLUSTER_NAME}"
fi

echo "Using kubectl context '${KUBE_CONTEXT}'..."
kubectl config use-context "${KUBE_CONTEXT}" >/dev/null

load_image() {
  local img="$1"
  echo "Loading image '${img}' into kind cluster '${CLUSTER_NAME}'..."
  if ! docker image inspect "${img}" >/dev/null 2>&1; then
    docker pull "${img}"
  fi
  if ! kind load docker-image "${img}" --name "${CLUSTER_NAME}" 2>/dev/null; then
    local node
    for node in $(kind get nodes --name "${CLUSTER_NAME}"); do
      docker save "${img}" | docker exec -i "${node}" ctr --namespace=k8s.io images import - >/dev/null
    done
  fi
}

echo "Installing Agent Sandbox CRD and controller..."
MANIFEST_TMP="$(mktemp)"
trap 'rm -f "${MANIFEST_TMP}"' EXIT
curl -fsSL "${AGENT_SANDBOX_MANIFEST}" -o "${MANIFEST_TMP}"

# Pre-load controller images into kind so pods start even when containerd cannot use host proxies.
while IFS= read -r img; do
  [ -n "${img}" ] || continue
  load_image "${img}"
done < <(awk '/^[[:space:]]*image:[[:space:]]*/ { gsub(/["'\'']/, "", $2); print $2 }' "${MANIFEST_TMP}" | sort -u)

kubectl --context "${KUBE_CONTEXT}" apply -f "${MANIFEST_TMP}"

echo "Waiting for Agent Sandbox controller to be ready..."
kubectl --context "${KUBE_CONTEXT}" wait \
  --for=condition=Established \
  crd/sandboxes.agents.x-k8s.io \
  --timeout=120s

if kubectl --context "${KUBE_CONTEXT}" get namespace agent-sandbox-system >/dev/null 2>&1; then
  kubectl --context "${KUBE_CONTEXT}" -n agent-sandbox-system rollout status \
    statefulset/agent-sandbox-controller --timeout=180s 2>/dev/null \
    || kubectl --context "${KUBE_CONTEXT}" -n agent-sandbox-system rollout status \
      deployment/agent-sandbox-controller --timeout=180s 2>/dev/null \
    || kubectl --context "${KUBE_CONTEXT}" -n agent-sandbox-system wait \
      --for=condition=Ready pod --all --timeout=180s
fi

echo "Applying sandbox namespace and RBAC..."
kubectl --context "${KUBE_CONTEXT}" apply -f "${REPO_ROOT}/examples/rbac.yaml"

echo "Building agent image '${AGENT_IMAGE}'..."
docker build -t "${AGENT_IMAGE}" "${REPO_ROOT}"

echo "Loading agent image '${AGENT_IMAGE}' into kind cluster..."
load_image "${AGENT_IMAGE}"

echo "Pre-loading sandbox image '${SANDBOX_IMAGE}' into kind cluster..."
load_image "${SANDBOX_IMAGE}"

echo ""
echo "Installed Sandbox CRD:"
kubectl --context "${KUBE_CONTEXT}" get crd sandboxes.agents.x-k8s.io -o wide
echo ""
kubectl --context "${KUBE_CONTEXT}" explain sandbox.spec

echo ""
echo "Kind cluster '${CLUSTER_NAME}' is ready with '${AGENT_IMAGE}' loaded."
echo "Configure secrets (copy ${SCRIPT_DIR}/dev.env.example to ${SCRIPT_DIR}/dev.env if needed), then run:"
echo "  make kind-run            # run agent as a Kubernetes Job on kind using '${AGENT_IMAGE}'"
echo "  ${SCRIPT_DIR}/run.sh     # or run agent CLI locally against kind"
