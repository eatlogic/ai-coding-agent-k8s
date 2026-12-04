# Kubernetes Kind Playground (`playground-k8s-kind`)

Local end-to-end playground for running `k8s-coding-agent` on a [kind](https://kind.sigs.k8s.io/) cluster with the [Kubernetes SIGs Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) controller, the `ghcr.io/eatlogic/coding-sandbox-go:latest` sandbox image, IBM Bob inference, and automatic draft PR publishing to `https://github.com/eatlogic/test-application-go`.

## Files

| File | Purpose |
| --- | --- |
| `up.sh` | Creates the `ai-coding-agent` kind cluster, installs the Agent Sandbox CRD/controller, applies RBAC (`../examples/rbac.yaml`), pre-loads images into kind, and prints the Sandbox CRD. |
| `down.sh` | Deletes the `ai-coding-agent` kind cluster. |
| `serve.sh` | Loads secrets from `dev.env`, auto-detects `IBM_BOB_INSTANCE_ID` and `IBM_BOB_TEAM_ID` via `/admin/v1/profile` if not set, and runs the A2A server with `agent.yaml`. |
| `deployment.yaml` | Single-replica A2A Deployment and Service, with health probes and artifact volume. |
| `agent.yaml` | Agent configuration (IBM Bob model/headers, target repo `eatlogic/test-application-go`, branch prefix `test-branch-`, `git` bootstrap, `go test -v ./...` verification, and draft PR publishing). |
| `sandbox.yaml` | `agents.x-k8s.io/v1beta1` `Sandbox` pod template using `ghcr.io/eatlogic/coding-sandbox-go:latest` with `workingDir: /app`. |
| `dev.env.example` | Sample secrets template. |
| `dev.env` | Your local secrets file (gitignored). |

## Prerequisites

- Docker running locally
- `kubectl` and `kind` installed and on `PATH`
- Python 3.11+ with the package installed in `.venv` from the repo root:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Quick Start

### 1. Configure Secrets

Copy the sample environment file and fill in your tokens:

```bash
cp playground-k8s-kind/dev.env.example playground-k8s-kind/dev.env
```

Edit `playground-k8s-kind/dev.env`:

- `IBM_BOB_API_KEY`: An IBM Bob **Inference** API key (a General key will not work for `/inference/v1/chat/completions`).
- `GITHUB_TOKEN`: A GitHub PAT with write access to `eatlogic/test-application-go`:
  - Fine-grained PAT: **Contents: Read and write** and **Pull requests: Read and write**
  - Classic PAT: `repo` scope

> `IBM_BOB_INSTANCE_ID` and `IBM_BOB_TEAM_ID` are optional in `dev.env` — `serve.sh` automatically resolves them from `${IBM_BOB_BASE_URL}/admin/v1/profile`.

### 2. Set Up the Kind Cluster

```bash
./playground-k8s-kind/up.sh
```

This script is idempotent and can be re-run safely. You can override defaults with environment variables:

```bash
CLUSTER_NAME=ai-coding-agent SANDBOX_IMAGE=ghcr.io/eatlogic/coding-sandbox-go:latest ./playground-k8s-kind/up.sh
```

### 3. Start the A2A Server

Deploy the server on kind and forward its Service:

```bash
make kind-serve
make kind-forward
```

Alternatively, host the server locally against the kind cluster:

```bash
./playground-k8s-kind/serve.sh --public-url http://localhost:8080
```

Use the [official A2A SDK client example](../README.md#option-a-official-a2a-python-sdk-a2a-sdk) or `curl` below to submit a task. The coding loop runs via `google.adk.agents.Agent` + `LiteLlm` with `StreamingMode.SSE` against IBM Bob's Chat Completions endpoint. There is no one-shot task CLI.

### 4. Submit a Task via A2A (`curl`)

Check the Agent Card and stream a coding task over SSE:

```bash
curl -fsS http://localhost:8080/.well-known/agent-card.json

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
        "parts": [{"text": "Write a Go program that prints Hello, I am goapp! Add tests and open a draft PR."}]
      }
    }
  }'
```

The Deployment advertises localhost for port-forwarded clients. For clients running elsewhere, change `--public-url` in `deployment.yaml` to a reachable base URL. Task records are in memory; use one replica. The example artifact volume is ephemeral. Configure a PVC for persistent reports and patches.

`make kind-config` reloads configuration and secrets; `make kind-serve` also restarts the Deployment to apply them (run `make docker-build` first if you have local code changes to load into kind). `make kind-logs` streams server logs.

## What Happens During a Run

1. Creates an isolated `Sandbox` resource (`coding-<session-id>`) in namespace `sandbox` running `ghcr.io/eatlogic/coding-sandbox-go:latest`.
2. Installs `git` and `ca-certificates` inside the sandbox (`workflow.bootstrap_commands`).
3. Clones `https://github.com/eatlogic/test-application-go.git` (`main`) and checks out `test-branch-<session-id>`.
4. Runs the `google.adk.agents.Agent` coding loop (`LiteLlm` with `StreamingMode.SSE`) against IBM Bob (`model: premium`) using `sandbox_exec` and `write_file`, streaming tokens and progress over A2A.
5. Snapshots the Git tree to `/artifacts/<session-id>/changes.patch` in the Deployment (local server: `../artifacts/`).
6. Runs `go test -v ./...` (`workflow.verification_commands`) and ensures verification does not modify tracked/untracked files.
7. Pushes `test-branch-<session-id>` via the GitHub Git Data API and opens a **draft PR**.
8. Deletes the `Sandbox` resource and writes `result.json` beside the patch.

## Teardown

To delete the local kind cluster:

```bash
./playground-k8s-kind/down.sh
```

## Troubleshooting

- **`GitHub POST git/blobs failed (HTTP 403)`**: Update `GITHUB_TOKEN` in `dev.env` to have Contents + Pull requests write permission on `eatlogic/test-application-go`.
- **Cloudflare `HTTP 403` on IBM Bob**: Ensure `agent.yaml` includes the `User-Agent` header and that `IBM_BOB_INSTANCE_ID` / `IBM_BOB_TEAM_ID` are populated (handled automatically by `serve.sh`).
- **Sandbox pod `CrashLoopBackOff` (`Could not import module "main"`)**: Keep `workingDir: /app` in `sandbox.yaml` so `uvicorn main:app` starts cleanly in `ghcr.io/eatlogic/coding-sandbox-go:latest`.
