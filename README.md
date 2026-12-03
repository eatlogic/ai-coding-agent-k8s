# AI Coding Agent on Kubernetes

Run an AI coding agent inside isolated [Kubernetes SIGs Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) pods. Give it a task and a Git repository—it spins up a fresh sandbox, writes code, runs your verification tests, saves a patch, opens a **draft GitHub PR**, and cleans up the sandbox automatically.

## Features

- **Isolated per-task sandboxes** via the `agents.x-k8s.io/v1beta1` Sandbox CRD (no local shell or Docker fallback).
- **Runs in-cluster or locally**: deploy the orchestrator as a Kubernetes `Job` using a least-privilege `ServiceAccount`, or run the CLI from your workstation.
- **Language-agnostic**: run Go, Python, Node, or any toolchain installed in your sandbox image.
- **Verified changes**: snapshots the exact Git tree (`changes.patch`) and blocks PR creation if tests fail or modify files.
- **Draft GitHub PRs**: publishes via the GitHub Git Data API—your `GITHUB_TOKEN` never enters the sandbox.
- **Flexible models & tools**: works with any streaming OpenAI-compatible Chat Completions endpoint (custom auth prefixes, headers, and MCP servers) plus built-in CVE advisory checks.

---

## How It Works

```mermaid
flowchart TD
    User["User / CI Trigger (Job or CLI)"] --> Orchestrator["k8s-coding-agent Orchestrator"]
    Orchestrator --> Validate["1. Validate config, secrets & CVE advisories"]
    Validate --> CreateSB["2. Create Sandbox CRD (coding-session)"]
    CreateSB --> Controller["Agent Sandbox Controller"]
    Controller --> Pod["Isolated Sandbox Pod (no K8s token)"]
    Orchestrator -- "3. kubectl exec (bootstrap & git clone)" --> Pod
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

## Run as a Kubernetes `Job` in Your Cluster

### 1. Install the Agent Sandbox Controller and RBAC

```bash
kubectl apply -f https://github.com/kubernetes-sigs/agent-sandbox/releases/latest/download/sandbox.yaml
kubectl apply -f examples/rbac.yaml
```

### 2. Create the ConfigMap and Secret

Prepare `agent.yaml` (omit `sandbox.context` when running in-cluster so `kubectl` uses the pod's `ServiceAccount`, and set `workflow.output_dir: /artifacts`) and `sandbox.yaml`, then create a `ConfigMap` and `Secret` in the `sandbox` namespace:

```bash
kubectl -n sandbox create configmap coding-agent-config \
  --from-file=agent.yaml=agent.yaml \
  --from-file=sandbox.yaml=sandbox.yaml \
  --from-literal=task.txt='Fix the parser bug for empty input and add a regression test.'

kubectl -n sandbox create secret generic coding-agent-secrets \
  --from-literal=OPENAI_API_KEY="$OPENAI_API_KEY" \
  --from-literal=GITHUB_TOKEN="$GITHUB_TOKEN"
```

### 3. Apply the `Job`

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: coding-agent-run
  namespace: sandbox
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 600
  template:
    metadata:
      labels:
        app: coding-agent-orchestrator
    spec:
      serviceAccountName: coding-agent
      automountServiceAccountToken: true
      restartPolicy: Never
      containers:
        - name: agent
          image: ghcr.io/eatlogic/ai-coding-agent-k8s:latest
          imagePullPolicy: IfNotPresent
          args:
            - run
            - --config
            - /config/agent.yaml
            - --task-file
            - /config/task.txt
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
```

Run it and stream logs:

```bash
kubectl apply -f job.yaml
kubectl -n sandbox logs -f job/coding-agent-run
```

> **Tip:** To persist `result.json` and `changes.patch` after the Job finishes, replace the `/artifacts` `emptyDir` with a `PersistentVolumeClaim`.

---

## Run Locally (CLI)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp examples/agent.yaml agent.yaml
cp examples/sandbox.yaml sandbox.yaml
export OPENAI_API_KEY='your-model-api-key'
export GITHUB_TOKEN='your-github-token'   # only if publish.enabled: true

k8s-coding-agent validate --config agent.yaml
k8s-coding-agent run --config agent.yaml \
  --task 'Fix the parser bug for empty input and add a regression test.'
```

Apply a saved patch locally at the recorded `base_sha`:

```bash
git apply --binary artifacts/<session-id>/changes.patch
```

---

## Kubernetes RBAC (Agent Role)

[examples/rbac.yaml](examples/rbac.yaml) defines the least-privilege, namespace-scoped permissions the orchestrator needs to kick off and manage Sandbox instances in the `sandbox` namespace:

| Resource | Name | Purpose |
| --- | --- | --- |
| `Namespace` | `sandbox` | Isolated namespace for Sandbox resources and pods. |
| `ServiceAccount` | `coding-agent` | Identity for the orchestrator Job/Pod (`automountServiceAccountToken: false` by default; opted in explicitly on the orchestrator Job). |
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

## Configuration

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

By default, only upstream `registry.k8s.io/agent-sandbox/{python-runtime-sandbox,sandboxd}` images with an explicit tag or digest are allowed. To use a custom toolchain image, allow its repository prefix explicitly:

```yaml
sandbox:
  manifest: sandbox.yaml
  allowed_image_prefixes:
    - ghcr.io/eatlogic/coding-sandbox-go
```

### Draft PRs & Credentials

Set `publish.enabled: true` and provide `GITHUB_TOKEN` with **Contents** and **Pull requests** write permissions on the target repository. The token stays on the orchestrator and is never exposed to the sandbox or model.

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

## Streaming & Python API

Stream structured NDJSON events for UIs or CI pipelines with `--json`:

```bash
k8s-coding-agent run --config agent.yaml --task-file task.txt --json
```

Or embed the workflow in Python:

```python
import asyncio
from pathlib import Path
from k8s_coding_agent.config import load_config
from k8s_coding_agent.workflow import Conversation


async def progress(event, data):
    if event == "token":
        print(data["text"], end="", flush=True)
    elif event == "progress":
        print(data["message"])


async def main():
    conversation = Conversation(load_config(Path("agent.yaml")))
    result = await conversation.turn("Add empty-input tests", progress=progress)
    print(result.get("pr_url") or result["patch"])


asyncio.run(main())
```

---

## CVE Advisory Checks

Look up reviewed CVE metadata before running a remediation task:

```bash
k8s-coding-agent advisory CVE-2024-12345
k8s-coding-agent run --config agent.yaml \
  --task 'Investigate CVE-2024-12345 and fix affected dependencies with regression tests.'
```

When a task references a CVE ID, the workflow validates it against GitHub's reviewed advisory API (and OSV for Consul Go modules) before allocating a sandbox and fails closed if reviewed evidence is missing or inconsistent.

---

## Development

```bash
pip install -e '.[dev]'
make lint
make test
```

---

## Local Playground Example (`kind`)

Want to test the complete end-to-end flow locally—building the agent Docker image, running it as a Kubernetes `Job` on a local [kind](https://kind.sigs.k8s.io/) cluster, spinning up `ghcr.io/eatlogic/coding-sandbox-go:latest`, verifying with `go test -v ./...`, and opening a draft PR?

**Prerequisites:** Docker, `kubectl`, `kind`, and Make.

```bash
# 1. Configure secrets (model API key + GitHub PAT with Contents & PR write permissions)
cp playground-k8s-kind/dev.env.example playground-k8s-kind/dev.env
# Edit playground-k8s-kind/dev.env

# 2. Build & load the agent image, create the kind cluster, install Agent Sandbox + RBAC,
#    sync ConfigMap/Secret, run the agent Job in-cluster, and stream logs
make kind-all

# Or run with a custom prompt:
make kind-run TASK='Add a --version flag to goapp with unit tests.'

# 3. Tear down the kind cluster when done
make kind-down
```

See [playground-k8s-kind/README.md](playground-k8s-kind/README.md) and [Makefile](Makefile) for all available targets (`kind-up`, `kind-load`, `kind-config`, `kind-run`, `kind-logs`, `kind-down`, and local CLI runner `./playground-k8s-kind/run.sh`).
