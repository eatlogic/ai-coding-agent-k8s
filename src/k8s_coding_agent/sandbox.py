"""Agent Sandbox CRD lifecycle and bounded execution through kubectl exec."""

import asyncio
import copy
import json
import os
import shlex
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import yaml

from .config import SandboxConfig, validate_image
from .errors import AgentError

RUN_LABEL = "coding-agent/run-id"
RESOURCE = "sandboxes.agents.x-k8s.io"

# Runs INSIDE the sandbox. Kill the entire process group on a command timeout.
RUNNER = """
import os, signal, subprocess, sys
command, cwd, timeout = sys.argv[1:]
p = subprocess.Popen(['/bin/sh', '-c', command], cwd=cwd, start_new_session=True)
try:
    code = p.wait(timeout=float(timeout))
except subprocess.TimeoutExpired:
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    print('Sandbox command timed out', file=sys.stderr)
    code = 124
sys.exit(code if code >= 0 else 128 - code)
"""


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool = False

    def checked(self):
        if self.exit_code:
            raise AgentError(f"Command failed ({self.exit_code}): {self.stderr or self.stdout}")
        return self


async def process(
    args: list[str],
    *,
    timeout: float,
    data: bytes | BinaryIO | None = None,
    limit: int = 100_000,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """No host shell; drain both pipes while bounding retained output."""
    stdin = asyncio.subprocess.DEVNULL
    if isinstance(data, bytes):
        stdin = asyncio.subprocess.PIPE
    elif data is not None:
        stdin = data

    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=stdin,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise AgentError(f"Cannot start {args[0]}: {exc}") from exc

    async def read(pipe):
        kept = bytearray()
        truncated = False
        while chunk := await pipe.read(8192):
            remaining = max(0, limit - len(kept))
            kept.extend(chunk[:remaining])
            truncated |= len(chunk) > remaining
        return kept.decode("utf-8", errors="replace"), truncated

    async def write():
        if isinstance(data, bytes):
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    try:
        async with asyncio.timeout(timeout):
            out, err, _, code = await asyncio.gather(
                read(proc.stdout), read(proc.stderr), write(), proc.wait()
            )
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    return CommandResult(code, out[0], err[0], out[1] or err[1])


def build_manifest(config: SandboxConfig, name: str) -> dict[str, Any]:
    try:
        if config.manifest:
            manifest = yaml.safe_load(config.manifest.read_text())
        else:
            manifest = {
                "apiVersion": config.api_version,
                "kind": "Sandbox",
                "metadata": {},
                "spec": {
                    "podTemplate": {
                        "spec": {
                            "automountServiceAccountToken": False,
                            "containers": [
                                {
                                    "name": config.container,
                                    "image": config.image,
                                    "resources": config.resources,
                                    "ports": [{"containerPort": 8888}],
                                }
                            ],
                        }
                    }
                },
            }
        manifest = copy.deepcopy(manifest)
        if manifest["kind"] != "Sandbox" or manifest["apiVersion"] not in {
            "agents.x-k8s.io/v1alpha1",
            "agents.x-k8s.io/v1beta1",
        }:
            raise ValueError("Only agents.x-k8s.io Sandbox manifests are supported")
        # Do not reuse a live object's identity, status or ownership metadata.
        meta = manifest.setdefault("metadata", {})
        manifest["metadata"] = {
            "name": name,
            "namespace": config.namespace,
            "annotations": {**meta.get("annotations", {}), **config.annotations},
            "labels": {**meta.get("labels", {}), **config.labels, RUN_LABEL: name},
        }
        manifest.pop("status", None)
        spec = manifest["spec"]
        template = spec["podTemplate"]
        podmeta = template.setdefault("metadata", {})
        podmeta["annotations"] = {**podmeta.get("annotations", {}), **config.pod_annotations}
        podmeta["labels"] = {**podmeta.get("labels", {}), RUN_LABEL: name}
        pod = template["spec"]
        containers = pod["containers"]
        if sum(c["name"] == config.container for c in containers) != 1:
            raise ValueError(f"Manifest requires one container named {config.container!r}")
        for container in containers + pod.get("initContainers", []):
            validate_image(container["image"], config.allowed_image_prefixes)
        if pod.get("ephemeralContainers"):
            raise ValueError("Ephemeral containers are not supported in the template")
        pod.setdefault("automountServiceAccountToken", False)
        if config.runtime_class:
            pod["runtimeClassName"] = config.runtime_class
        # TTL protects against client crashes; v1beta1 uses top-level shutdown fields.
        ttl_fields = {
            "shutdownTime": (datetime.now(UTC) + timedelta(seconds=config.ttl_seconds)).isoformat(),
            "shutdownPolicy": "Delete",
        }
        if manifest["apiVersion"] == "agents.x-k8s.io/v1alpha1":
            spec.setdefault("lifecycle", {}).update(ttl_fields)
        else:
            spec.pop("lifecycle", None)
            spec.update(ttl_fields)
        return manifest
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
        raise AgentError(f"Invalid Sandbox manifest: {exc}") from exc


class Sandbox:
    def __init__(self, config: SandboxConfig, name: str):
        self.config = config
        self.name = name
        self.pod: str | None = None
        self.attempted = False
        # client-go skips in-cluster config if --request-timeout is set without a kubeconfig.
        self._in_cluster = (
            not config.context
            and bool(os.getenv("KUBERNETES_SERVICE_HOST"))
            and Path("/var/run/secrets/kubernetes.io/serviceaccount/token").is_file()
            and not os.getenv("KUBECONFIG")
            and not (Path.home() / ".kube/config").is_file()
        )

    async def kubectl(
        self,
        *args: str,
        timeout: float = 60,
        data: bytes | BinaryIO | None = None,
        limit: int | None = None,
    ) -> CommandResult:
        prefix = ["kubectl"]
        if self.config.context:
            prefix += ["--context", self.config.context]
        prefix += ["--namespace", self.config.namespace]
        if not self._in_cluster:
            prefix.append(f"--request-timeout={int(timeout)}s")
        return await process(
            prefix + list(args),
            timeout=timeout,
            data=data,
            limit=limit or self.config.max_output_bytes,
        )

    async def create(self):
        manifest = build_manifest(self.config, self.name)
        self.attempted = True
        result = await self.kubectl(
            "create", "-f", "-", "-o", "json", data=json.dumps(manifest).encode()
        )
        result.checked()
        timeout = self.config.startup_timeout_seconds
        (
            await self.kubectl(
                "wait",
                f"{RESOURCE}/{self.name}",
                "--for=condition=Ready",
                f"--timeout={timeout}s",
                timeout=timeout + 10,
            )
        ).checked()
        resource = json.loads(
            (await self.kubectl("get", RESOURCE, self.name, "-o", "json")).checked().stdout
        )
        uid = resource["metadata"]["uid"]
        pods = json.loads(
            (await self.kubectl("get", "pods", "-o", "json", "-l", f"{RUN_LABEL}={self.name}"))
            .checked()
            .stdout
        )
        owned = [
            p
            for p in pods["items"]
            if any(
                owner.get("uid") == uid and owner.get("controller")
                for owner in p["metadata"].get("ownerReferences", [])
            )
        ]
        if len(owned) != 1:
            raise AgentError("Expected exactly one controller-owned Sandbox pod")
        self.pod = owned[0]["metadata"]["name"]

    async def run(self, command: str, *, cwd: str = "/tmp", limit: int | None = None):
        if not self.pod:
            raise AgentError("Sandbox pod is not ready")
        timeout = self.config.command_timeout_seconds
        return await self.kubectl(
            "exec",
            self.pod,
            "-c",
            self.config.container,
            "--",
            "python3",
            "-c",
            RUNNER,
            command,
            cwd,
            str(timeout),
            timeout=timeout + 15,
            limit=limit,
        )

    async def import_pack(self, pack: Path, workdir: str, base: str, branch: str, sha: str):
        """Build the working tree from Git objects without importing host configuration."""
        if not self.pod:
            raise AgentError("Sandbox pod is not ready")
        directory = shlex.quote(workdir)
        init = await self.run(
            f'mkdir -p {directory} && cd {directory} && test -z "$(ls -A)" && git init -q'
        )
        init.checked()

        # kubectl reads directly from disk, so memory use is independent of repository size.
        with pack.open("rb") as stream:
            result = await self.kubectl(
                "exec",
                "-i",
                self.pod,
                "-c",
                self.config.container,
                "--",
                "git",
                "-C",
                workdir,
                "index-pack",
                "--stdin",
                data=stream,
                timeout=self.config.command_timeout_seconds,
            )
            result.checked()

        git = "git -c core.hooksPath=/dev/null"
        result = await self.run(
            f"echo {shlex.quote(sha)} > .git/shallow && "
            f"{git} update-ref {shlex.quote('refs/heads/' + base)} {shlex.quote(sha)} && "
            f"{git} checkout -b {shlex.quote(branch)} {shlex.quote(sha)} && git rev-parse HEAD",
            cwd=workdir,
        )
        if result.checked().stdout.strip() != sha:
            raise AgentError("Sandbox checkout does not match the fetched commit")

    async def checkout(self, url: str, base: str, branch: str, workdir: str) -> str:
        q = shlex.quote
        result = await self.run(
            f"git -c core.hooksPath=/dev/null clone --single-branch --branch {q(base)} "
            f"-- {q(url)} {q(workdir)} && cd {q(workdir)} && "
            f"git -c core.hooksPath=/dev/null checkout -b {q(branch)} && git rev-parse HEAD"
        )
        sha = result.checked().stdout.strip().splitlines()[-1]
        if len(sha) not in {40, 64} or any(c not in "0123456789abcdef" for c in sha):
            raise AgentError("Clone did not return a valid Git commit SHA")
        return sha

    async def destroy(self):
        if not self.attempted:
            return
        result = await self.kubectl("get", RESOURCE, self.name, "--ignore-not-found", "-o", "json")
        result.checked()
        if not result.stdout.strip():
            return
        metadata = json.loads(result.stdout)["metadata"]
        if metadata.get("labels", {}).get(RUN_LABEL) != self.name:
            raise AgentError("Refusing to delete a Sandbox without this run's ownership label")
        timeout = self.config.cleanup_timeout_seconds
        (
            await self.kubectl(
                "delete",
                RESOURCE,
                self.name,
                "--ignore-not-found",
                "--cascade=foreground",
                "--wait=true",
                f"--timeout={timeout}s",
                timeout=timeout + 10,
            )
        ).checked()
