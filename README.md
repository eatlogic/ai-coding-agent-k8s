# AI Coding Agent on Kubernetes

Run an AI coding agent inside isolated [Kubernetes SIGs Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) pods. Give it a task and a Git repository—it spins up a fresh sandbox, writes code, runs your verification tests, saves a patch, opens a **draft GitHub PR**, and cleans up the sandbox automatically.

## Features

- **Isolated per-task sandboxes** via the `agents.x-k8s.io/v1beta1` Sandbox CRD (no local shell or Docker fallback).
- **Official A2A SDK**: inbound agent requests use the Linux Foundation [A2A protocol](https://a2a-protocol.org/) through [`a2a-sdk`](https://github.com/a2aproject/a2a-python) (A2A 1.0 JSON-RPC and SSE streaming).
- **Google ADK Runtime**: the coding loop runs on `google.adk.agents.Agent` (`google-adk`) with `LiteLlm` and `StreamingMode.SSE`, supporting any OpenAI-compatible `/chat/completions` endpoint (custom auth prefixes, headers, and MCP servers) plus built-in CVE advisory checks.
- **Language-agnostic**: run Go, Python, Node, or any toolchain installed in your sandbox image.
- **Verified changes**: snapshots the exact Git tree (`changes.patch`) and blocks PR creation if tests fail or modify files.
- **Draft GitHub PRs**: publishes via the GitHub Git Data API—your `GITHUB_TOKEN` never enters the sandbox.

---

## How It Works

```mermaid
flowchart TD
    User["A2A Client / Agent"] --> A2A["Official A2A SDK (JSON-RPC + SSE)"]
    A2A --> Orchestrator["k8s-coding-agent Orchestrator"]
    Orchestrator --> Validate["1. Validate config, secrets & CVE advisories"]
    Validate --> CreateSB["2. Create Sandbox CRD (coding-session)"]
    CreateSB --> Controller["Agent Sandbox Controller"]
    Controller --> Pod["Isolated Sandbox Pod (no K8s token)"]
    Orchestrator -- "3. kubectl exec (bootstrap & checkout)" --> Pod
    Orchestrator <--> Model["4. Streaming LLM API (Chat Completions + tools)"]
    Orchestrator -- "5. sandbox_exec / write_file" --> Pod
    Orchestrator -- "6. Snapshot Git tree (changes.patch) & run verify tests" --> Pod
    Orchestrator -- "7. Push branch & open Draft PR (GITHUB_TOKEN)" --> GitHub["GitHub API"]
    Orchestrator -- "8. Delete Sandbox (foreground cascade + TTL)" --> CreateSB
```

Each run executes a strict, bounded pipeline:

1. **Validate** config, secret references, Sandbox YAML, and any task CVE IDs before allocating cluster resources.
2. **Create Sandbox** (`coding-<session-id>`) in your target namespace and wait for its controller-owned pod to be `Ready`.
3. **Bootstrap & Clone** your repository on a fresh branch (`<branch_prefix><session-id>`).
4. **Solve** in a bounded coding loop using `sandbox_exec`, `write_file`, `cve_advisor`, and any configured MCP tools.
5. **Snapshot & Verify**: writes `artifacts/<session-id>/changes.patch`, then runs `workflow.verification_commands`. Nonzero exit codes or files modified during verification block publishing.
6. **Publish (optional)**: commits the exact verified Git tree via the GitHub Git Data API and opens a **draft PR**.
7. **Cleanup**: deletes the Sandbox with foreground cascading deletion (even on error, timeout, or SIGTERM), with a controller-managed `shutdownTime` TTL as a safety net.

---

## Quickstart: Deploy on Kubernetes

### 1. Install the Agent Sandbox Controller & RBAC

```bash
kubectl apply -f https://github.com/kubernetes-sigs/agent-sandbox/releases/latest/download/sandbox.yaml
kubectl apply -f examples/rbac.yaml
```

### 2. Create `agent.yaml` and `sandbox.yaml`

For in-cluster deployment, omit `sandbox.context` (so the orchestrator uses its in-cluster ServiceAccount) and set `workflow.output_dir: /artifacts`.

**`agent.yaml`** (see [examples/agent.yaml](examples/agent.yaml)):

```yaml
model:
  model: gpt-4.1
  base_url: https://api.openai.com/v1
  api_key_env: OPENAI_API_KEY
  max_output_tokens: 4096

repository:
  url: https://github.com/YOUR_ORG/YOUR_REPO.git
  base_branch: main
  branch_prefix: ai-coding/
  workdir: /tmp/workspace

sandbox:
  namespace: sandbox
  manifest: sandbox.yaml
  container: workspace
  startup_timeout_seconds: 300
  command_timeout_seconds: 300
  ttl_seconds: 7200
  annotations:
    coding-agent/purpose: coding-workflow

workflow:
  max_turns: 30
  timeout_seconds: 3600
  output_dir: /artifacts
  bootstrap_commands:
    - apt-get update && apt-get install -y --no-install-recommends git ca-certificates
  verification_commands:
    - python3 -m pytest -q
  instructions: |
    Install this repository's development dependencies before running tests.
    Follow repository instructions. Keep changes focused and explain verification.

publish:
  enabled: false          # Set true to open a draft PR on GitHub
  github_token_env: GITHUB_TOKEN
  title_prefix: "AI coding: "

mcp_servers: []
```

**`sandbox.yaml`** (see [examples/sandbox.yaml](examples/sandbox.yaml)):

```yaml
apiVersion: agents.x-k8s.io/v1beta1
kind: Sandbox
metadata:
  name: replaced-per-run
  annotations:
    example.com/team: engineering
spec:
  podTemplate:
    metadata:
      annotations: {}
    spec:
      automountServiceAccountToken: false
      securityContext:
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: workspace
          image: registry.k8s.io/agent-sandbox/python-runtime-sandbox:v0.1.0
          imagePullPolicy: IfNotPresent
          # Root is needed only for this example's apt-based bootstrap.
          # For a pre-provisioned toolchain, use the runtime image's non-root user.
          securityContext:
            runAsUser: 0
            allowPrivilegeEscalation: false
          ports:
            - containerPort: 8888
          resources:
            requests:
              cpu: 250m
              memory: 512Mi
            limits:
              cpu: "2"
              memory: 4Gi
```

### 3. Create the ConfigMap and Secret

Store `agent.yaml` and `sandbox.yaml` in a ConfigMap (`coding-agent-config`) and your credentials in a Secret (`coding-agent-secrets`):

```bash
kubectl -n sandbox create configmap coding-agent-config \
  --from-file=agent.yaml=agent.yaml \
  --from-file=sandbox.yaml=sandbox.yaml

kubectl -n sandbox create secret generic coding-agent-secrets \
  --from-literal=OPENAI_API_KEY="$OPENAI_API_KEY" \
  --from-literal=GITHUB_TOKEN="$GITHUB_TOKEN"
```

### 4. Deploy the Orchestrator (`deployment.yaml`)

Save the following as `deployment.yaml` (see [playground-k8s-kind/deployment.yaml](playground-k8s-kind/deployment.yaml)):

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: coding-agent
  namespace: sandbox
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: coding-agent-orchestrator
  template:
    metadata:
      labels:
        app: coding-agent-orchestrator
    spec:
      serviceAccountName: coding-agent
      automountServiceAccountToken: true
      terminationGracePeriodSeconds: 90
      containers:
        - name: agent
          image: ghcr.io/eatlogic/ai-coding-agent-k8s:latest
          imagePullPolicy: IfNotPresent
          args:
            - --config
            - /config/agent.yaml
            - --public-url
            - http://localhost:8080
          ports:
            - name: a2a
              containerPort: 8080
          readinessProbe:
            httpGet:
              path: /healthz
              port: a2a
          livenessProbe:
            httpGet:
              path: /healthz
              port: a2a
          envFrom:
            - secretRef:
                name: coding-agent-secrets
          volumeMounts:
            - name: config
              mountPath: /config
              readOnly: true
            - name: artifacts
              mountPath: /artifacts
      volumes:
        - name: config
          configMap:
            name: coding-agent-config
        - name: artifacts
          emptyDir: {}
---
apiVersion: v1
kind: Service
metadata:
  name: coding-agent
  namespace: sandbox
spec:
  selector:
    app: coding-agent-orchestrator
  ports:
    - name: a2a
      port: 8080
      targetPort: a2a
```

Apply it and port-forward the Service to `localhost:8080`:

```bash
kubectl apply -f deployment.yaml
kubectl -n sandbox rollout status deployment/coding-agent --timeout=120s
kubectl -n sandbox port-forward service/coding-agent 8080:8080
```

> **Notes:**
> - Keep `replicas: 1`: task state is stored in memory and is lost on restart.
> - Replace the `/artifacts` `emptyDir` with a PVC to persist patches and `result.json` across pod replacements.
> - Set `--public-url` to the base URL reachable by clients when exposing the Service externally.

---

## Submitting Tasks via A2A

Verify the server is healthy and inspect its A2A 1.0 Agent Card:

```bash
curl -fsS http://localhost:8080/healthz
curl -fsS http://localhost:8080/.well-known/agent-card.json
```

### Option A: Official A2A Python SDK (`a2a-sdk`)

```python
import asyncio
import httpx
from google.protobuf.json_format import MessageToDict
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_message_text, new_text_message
from a2a.types import Role, SendMessageRequest


async def main():
    # Add headers={"Authorization": "Bearer ..."} when --auth-token-env is enabled.
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=None)) as http:
        client = await create_client(
            "http://localhost:8080",
            ClientConfig(httpx_client=http, streaming=True),
        )
        request = SendMessageRequest(
            message=new_text_message(
                "Fix the parser bug for empty input and add regression tests.",
                role=Role.ROLE_USER,
            )
        )
        async for event in client.send_message(request):
            if event.HasField("task"):
                print("Task:", event.task.id)
            elif event.HasField("status_update"):
                print(get_message_text(event.status_update.status.message))
            elif event.HasField("artifact_update"):
                artifact = event.artifact_update.artifact
                print("Artifact:", artifact.name)
                for part in artifact.parts:
                    if part.HasField("text"):
                        print(part.text)
                    elif part.HasField("data"):
                        print(MessageToDict(part.data))


asyncio.run(main())
```

### Option B: Direct A2A 1.0 JSON-RPC (`curl`)

Include `A2A-Version: 1.0` and the A2A 1.0 message payload:

```bash
curl -N http://localhost:8080/a2a \
  -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' \
  -d '{
    "jsonrpc": "2.0",
    "id": "1",
    "method": "SendStreamingMessage",
    "params": {
      "message": {
        "messageId": "request-1",
        "role": "ROLE_USER",
        "parts": [{"text": "Add empty-input regression tests."}]
      }
    }
  }'
```

### A2A Endpoints & Streaming

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/.well-known/agent-card.json` | Public | A2A 1.0 Agent Card (`capabilities.streaming: true`, supported `JSONRPC` interface at `/a2a`). |
| `GET` | `/healthz` | Public | Liveness/readiness health check (`{"status": "ok"}`). |
| `POST` | `/a2a` | Optional Bearer | A2A 1.0 JSON-RPC endpoint supporting `SendMessage`, `SendStreamingMessage` (SSE), `GetTask`, `CancelTask`, and `SubscribeToTask`. |

- Pass `--auth-token-env A2A_AUTH_TOKEN` to require `Authorization: Bearer <token>` on `/a2a` RPC calls.
- **SSE Streaming (`SendStreamingMessage` / `SubscribeToTask`)**: The ADK `Runner` executes with `StreamingMode.SSE` and forwards real-time `status_update` events to your UI or A2A client:
  - **Lifecycle updates**: `"Starting coding workflow"`, `"Creating Sandbox ..."`, `"Bootstrapping sandbox toolchain"`, `"Cloning repository"`, `"Coding turn N"`, `"Saving change snapshot"`, `"Verifying: ..."`, `"Publishing draft PR"`, `"Cleaning up Sandbox ..."`.
  - **Live model tokens**: partial assistant text chunks streamed directly as `status_update` messages.
  - **Structured progress**: `[tool_start]`, `[verification]`, `[published_branch]`, and `[cleanup_error]` JSON lines.
  - **Final artifacts**: `summary` (text) and `result` (structured JSON with `session`, `branch`, `base_sha`, `patch`, `verification`, `pr_url`, and `cleanup`).

---

## Model Integration (`google.adk.agents.Agent` + `LiteLlm`)

While inbound requests use **A2A**, the orchestrator's coding loop runs on `google.adk.agents.Agent` with `LiteLlm` (`StreamingMode.SSE`) targeting your LLM's OpenAI-compatible `/chat/completions` endpoint (`<model.base_url>/chat/completions`) with tool calling (`sandbox_exec`, `write_file`, `cve_advisor`, and any configured MCP tools).

### Standard OpenAI / Compatible Endpoint

```yaml
model:
  model: gpt-4.1
  base_url: https://api.openai.com/v1
  api_key_env: OPENAI_API_KEY
  max_output_tokens: 4096
  parameters:
    temperature: 0.2
```

### Custom Auth Prefix & Headers (e.g., Enterprise Gateways)

Use `api_key_prefix`, `headers`, and `headers_from_env` when your Chat Completions gateway requires custom headers or non-Bearer authorization:

```yaml
model:
  model: premium
  base_url: https://api.us-east.bob.ibm.com/inference/v1
  api_key_env: IBM_BOB_API_KEY
  api_key_prefix: "apikey "
  headers:
    User-Agent: "Mozilla/5.0 (Macintosh) bob-ide/1.0 Electron/28.0.0 Safari/537.36"
  headers_from_env:
    x-instance-id: IBM_BOB_INSTANCE_ID
    x-team-id: IBM_BOB_TEAM_ID
  max_output_tokens: 4096
```

Under the hood, the orchestrator sends a streaming `POST <base_url>/chat/completions` request equivalent to:

```bash
curl -N "$BASE_URL/chat/completions" \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4.1",
    "stream": true,
    "max_tokens": 4096,
    "messages": [
      {"role": "system", "content": "..."},
      {"role": "user", "content": "Fix the parser bug for empty input..."}
    ],
    "tools": [
      {"type": "function", "function": {"name": "sandbox_exec", "...": "..."}},
      {"type": "function", "function": {"name": "write_file", "...": "..."}}
    ]
  }'
```

---

## Run Locally (Outside Cluster)

You can also run the orchestrator locally against any kubeconfig context (set `sandbox.context` in `agent.yaml`):

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp examples/agent.yaml agent.yaml
cp examples/sandbox.yaml sandbox.yaml
export OPENAI_API_KEY='your-model-api-key'
export GITHUB_TOKEN='your-github-token'   # for private GitHub checkout or PR publishing

k8s-coding-agent --config agent.yaml --public-url http://localhost:8080
```

Apply a saved patch locally at the recorded `base_sha`:

```bash
git apply --binary artifacts/<session-id>/changes.patch
```

---

## Kubernetes RBAC (Agent Role)

[examples/rbac.yaml](examples/rbac.yaml) defines the least-privilege, namespace-scoped permissions the orchestrator needs to manage `Sandbox` instances in the `sandbox` namespace:

| Resource | Name | Purpose |
| --- | --- | --- |
| `Namespace` | `sandbox` | Isolated namespace for Sandbox resources and pods. |
| `ServiceAccount` | `coding-agent` | Identity for the orchestrator Deployment/Pod (`automountServiceAccountToken: false` by default; opted in explicitly on the orchestrator Deployment). |
| `Role` | `coding-agent` | Grants scoped permissions (table below) inside `sandbox`. |
| `RoleBinding` | `coding-agent` | Binds the `coding-agent` Role to the `coding-agent` ServiceAccount. |

### Role Permissions

| API Group | Resource | Verbs | Why it is needed |
| --- | --- | --- | --- |
| `agents.x-k8s.io` | `sandboxes` | `create`, `get`, `list`, `watch`, `delete` | Create a per-session `Sandbox`, wait for `Ready`, verify ownership, and delete on cleanup. |
| `""` (core) | `pods` | `get`, `list` | Locate the single controller-owned pod backing the `Sandbox`. |
| `""` (core) | `pods/exec` | `create`, `get` | Run bootstrap, clone, coding, snapshot, and verification commands via `kubectl exec`. |

> **Isolation note:** This Role belongs strictly to the **orchestrator**. Sandbox pods set `automountServiceAccountToken: false` and never receive the `coding-agent` token or Kubernetes API access.

---

## Configuration Reference

Start from [examples/agent.yaml](examples/agent.yaml). File paths are relative to the config file, and secrets are referenced by environment variable name.

| Section | Key Options |
| --- | --- |
| `model` | `model`, `base_url`, `api_key_env`, `api_key_prefix` (default `"Bearer "`), `headers`, `headers_from_env`, `max_output_tokens`, `parameters` |
| `repository` | HTTPS `url`, `base_branch`, `branch_prefix` (default `"ai-coding/"`), sandbox `workdir` |
| `sandbox` | `namespace`, `context`, `api_version`, `manifest`, `image`, `allowed_image_prefixes`, `container`, `runtime_class`, `annotations`, `pod_annotations`, `resources`, timeouts, `ttl_seconds` |
| `workflow` | `bootstrap_commands`, `verification_commands`, `instructions`, `max_turns`, `timeout_seconds`, `output_dir` |
| `publish` | `enabled` (default `false`), `github_token_env`, `title_prefix` |
| `mcp_servers` | Named `stdio` or `streamable_http` MCP servers with explicit `allowed_tools` |

### Custom Sandbox Images

By default, only upstream `registry.k8s.io/agent-sandbox/{python-runtime-sandbox,sandboxd}` images with an explicit tag or digest are allowed. To use a custom toolchain image, allow its repository prefix explicitly in `agent.yaml`:

```yaml
sandbox:
  manifest: sandbox.yaml
  allowed_image_prefixes:
    - ghcr.io/eatlogic/coding-sandbox-go
```

### Draft PRs & Credentials

For private GitHub repositories, set the environment variable named by `publish.github_token_env` (default `GITHUB_TOKEN`) on the orchestrator. Checkout alone needs **Contents** read access and works with publishing disabled. Install Git on the orchestrator if running outside the provided image.

With a token and a standard `https://github.com/owner/repo.git` URL, the orchestrator fetches one revision and streams its compressed Git objects into the pod. The sandbox creates a local branch without a remote. History-dependent commands see only the base commit. Without a token or for other hosts, the sandbox clones directly.

Set `publish.enabled: true` and provide `GITHUB_TOKEN` with **Contents** and **Pull requests** write permissions on the target repository. The token stays on the orchestrator and is never exposed to the sandbox or model.

### Outbound Endpoints Used by the Orchestrator

| Service | Endpoint |
| --- | --- |
| **Model API** | `<model.base_url>/chat/completions` |
| **GitHub PR Publishing** | `https://api.github.com/repos/<owner>/<repo>/...` |
| **CVE Advisories** | `https://api.github.com/advisories` and `https://api.osv.dev/v1/vulns/<id>` |
| **MCP Servers** | Configured `streamable_http` URLs (or local `stdio` commands) |

---

## CVE Advisory Checks

Submit a remediation request through A2A, for example: “Investigate CVE-2024-12345 and fix affected dependencies with regression tests.”

When a task references a CVE ID, the workflow validates it against GitHub's reviewed advisory API (and OSV for Consul Go modules) before allocating a sandbox and fails closed if reviewed evidence is missing or inconsistent.

---

## Container Image & Releases (`ghcr.io`)

The included [Dockerfile](Dockerfile) packages `k8s-coding-agent` and `kubectl` as a non-root image, and [.github/workflows/release.yml](.github/workflows/release.yml) automatically builds and pushes multi-arch (`linux/amd64`, `linux/arm64`) images to `ghcr.io` on pushes to `main` and `v*.*.*` tags.

Build and push manually with Make or Docker:

```bash
make docker-build
echo "$GITHUB_TOKEN" | docker login ghcr.io -u <github-username> --password-stdin
make docker-push
```

---

## Development

```bash
pip install -e '.[dev]'
make lint
make test
```

---

## Local Playground Example (`kind`)

Run the A2A server on a local [kind](https://kind.sigs.k8s.io/) cluster with IBM Bob inference and the Go sandbox example:

```bash
cp playground-k8s-kind/dev.env.example playground-k8s-kind/dev.env
# Edit dev.env with your model and GitHub credentials.
make kind-all
make kind-forward
# Submit requests from an A2A client in another terminal.
```

Use `make kind-logs` for server logs and `make kind-down` to delete the cluster. Alternatively, `./playground-k8s-kind/serve.sh` hosts the A2A server locally against kind. See [the playground guide](playground-k8s-kind/README.md).
