SHELL := /usr/bin/env bash
.SHELLFLAGS := -euo pipefail -c

IMAGE ?= ghcr.io/eatlogic/ai-coding-agent-k8s:latest
CLUSTER_NAME ?= ai-coding-agent
KUBE_CONTEXT := kind-$(CLUSTER_NAME)
NAMESPACE ?= sandbox
ENV_FILE ?= playground-k8s-kind/dev.env

.PHONY: help docker-build docker-push kind-up kind-down kind-load kind-config kind-serve kind-logs kind-forward kind-all lint test

help: ## Show available targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

docker-build: ## Build the agent Docker image ($(IMAGE))
	docker build -t "$(IMAGE)" .

docker-push: ## Push the agent Docker image to ghcr.io
	docker push "$(IMAGE)"

kind-up: ## Create/prepare kind cluster, build & load $(IMAGE), install Agent Sandbox CRD/controller, and apply RBAC
	CLUSTER_NAME="$(CLUSTER_NAME)" AGENT_IMAGE="$(IMAGE)" ./playground-k8s-kind/up.sh

kind-down: ## Delete the kind cluster
	CLUSTER_NAME="$(CLUSTER_NAME)" ./playground-k8s-kind/down.sh

kind-load: ## Load $(IMAGE) into the kind cluster
	@echo "Loading '$(IMAGE)' into kind cluster '$(CLUSTER_NAME)'..."
	@if ! kind load docker-image "$(IMAGE)" --name "$(CLUSTER_NAME)" 2>/dev/null; then \
		for node in $$(kind get nodes --name "$(CLUSTER_NAME)"); do \
			docker save "$(IMAGE)" | docker exec -i "$$node" ctr --namespace=k8s.io images import - >/dev/null; \
		done; \
	fi

kind-config: ## Sync ConfigMap (agent.yaml, sandbox.yaml) and Secret (dev.env) to kind
	@test -f "$(ENV_FILE)" || { echo "Error: $(ENV_FILE) not found. Copy playground-k8s-kind/dev.env.example to $(ENV_FILE) first." >&2; exit 1; }
	@TMP_DIR="$$(mktemp -d)"; \
	trap 'rm -rf "$$TMP_DIR"' EXIT; \
	sed -E '/^[[:space:]]*context:/d; s|^([[:space:]]*output_dir:).*|\1 /artifacts|' playground-k8s-kind/agent.yaml > "$$TMP_DIR/agent.yaml"; \
	kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" create configmap coding-agent-config \
		--from-file=agent.yaml="$$TMP_DIR/agent.yaml" \
		--from-file=sandbox.yaml=playground-k8s-kind/sandbox.yaml \
		--dry-run=client -o yaml | kubectl --context "$(KUBE_CONTEXT)" apply -f -; \
	set -a; source "$(ENV_FILE)"; set +a; \
	UA="Mozilla/5.0 (Macintosh) bob-ide/1.0 Electron/28.0.0 Safari/537.36"; \
	BOB_API_BASE="$${IBM_BOB_BASE_URL:-https://api.us-east.bob.ibm.com}"; \
	BOB_API_BASE="$${BOB_API_BASE%/}"; \
	if [[ -n "$${IBM_BOB_API_KEY:-}" ]] && { [[ -z "$${IBM_BOB_INSTANCE_ID:-}" ]] || [[ -z "$${IBM_BOB_TEAM_ID:-}" ]]; }; then \
		PROFILE="$$(curl -fsS -H "Authorization: apikey $${IBM_BOB_API_KEY}" -H "User-Agent: $${UA}" "$${BOB_API_BASE}/admin/v1/profile" 2>/dev/null || true)"; \
		if [[ -n "$$PROFILE" ]]; then \
			[[ -z "$${IBM_BOB_INSTANCE_ID:-}" ]] && export IBM_BOB_INSTANCE_ID="$$(python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("instances") or [{}])[0].get("instance_id",""))' <<< "$$PROFILE")"; \
			[[ -z "$${IBM_BOB_TEAM_ID:-}" ]] && export IBM_BOB_TEAM_ID="$$(python3 -c 'import json,sys; d=json.load(sys.stdin); print((((d.get("instances") or [{}])[0].get("teams") or [{}])[0]).get("id",""))' <<< "$$PROFILE")"; \
		fi; \
	fi; \
	SECRET_ARGS=(); \
	for var in IBM_BOB_API_KEY IBM_BOB_BASE_URL IBM_BOB_MODEL IBM_BOB_INFERENCE_ENDPOINT IBM_BOB_INSTANCE_ID IBM_BOB_TEAM_ID GITHUB_TOKEN OPENAI_API_KEY; do \
		val="$${!var:-}"; \
		[[ -n "$$val" ]] && SECRET_ARGS+=(--from-literal="$${var}=$${val}"); \
	done; \
	kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" create secret generic coding-agent-secrets \
		"$${SECRET_ARGS[@]}" \
		--dry-run=client -o yaml | kubectl --context "$(KUBE_CONTEXT)" apply -f -

kind-serve: kind-load kind-config ## Deploy the A2A server on kind
	@sed "s|image: ghcr.io/eatlogic/ai-coding-agent-k8s:latest|image: $(IMAGE)|" playground-k8s-kind/deployment.yaml \
		| kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" apply -f -
	@kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" rollout restart deployment/coding-agent
	@kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" rollout status deployment/coding-agent --timeout=120s

kind-forward: ## Forward the A2A service to localhost:8080
	kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" port-forward service/coding-agent 8080:8080

kind-logs: ## Stream logs from the A2A server
	kubectl --context "$(KUBE_CONTEXT)" -n "$(NAMESPACE)" logs -f deployment/coding-agent

kind-all: kind-up kind-serve ## Build & load image, prepare kind, and deploy the A2A server

lint: ## Run ruff lint and format checks
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

test: ## Run unit tests
	.venv/bin/pytest -q
