"""Create → checkout → solve → snapshot → verify → draft PR → cleanup."""

import asyncio
import json
import secrets
from contextlib import suppress
from pathlib import Path

import httpx

from .advisory import CVE_PATTERN, Advisor
from .agent import CodingAgent
from .checkout import checkout_repository
from .config import Config, secret
from .errors import AdvisoryError, AgentError
from .mcp import MCPTools
from .publish import github_repo, publish, snapshot
from .sandbox import Sandbox, build_manifest


async def noop_emit(event: str, data: dict):
    pass


class Conversation:
    """One task per session. Call cancel() from another task to interrupt an active run."""

    def __init__(self, config: Config):
        self.config = config
        self.sid = secrets.token_hex(8)
        self.name = "coding-" + self.sid
        self.branch = config.repository.branch_prefix + self.sid
        self.stage = "ready"
        self.lock = asyncio.Lock()
        self.active: asyncio.Task | None = None

    async def cancel(self):
        if self.active and not self.active.done():
            self.active.cancel()
            try:
                await self.active
            except asyncio.CancelledError:
                pass
        self.stage = "finished"

    async def turn(self, text: str, progress=None) -> dict:
        emit = progress or noop_emit
        if text.strip() in {"help", "/help"}:
            return {
                "message": "Describe a coding task or CVE. Checks run before optional draft PRs."
            }
        if text.strip() == "/cancel":
            await self.cancel()
            return {"message": "Cancelled. Any active run has completed its cleanup attempt."}
        if not text.strip():
            raise AgentError("Task cannot be empty")
        async with self.lock:
            if self.stage != "ready":
                raise AgentError("This session is closed. Create a new Conversation.")
            self.stage = "running"
            self.active = asyncio.current_task()
            sandbox = Sandbox(self.config.sandbox, self.name)
            report = {
                "session": self.sid,
                "sandbox": self.name,
                "namespace": self.config.sandbox.namespace,
                "branch": self.branch,
                "status": "running",
                "verification": [],
            }
            output: Path | None = None
            try:
                async with asyncio.timeout(self.config.workflow.timeout_seconds):
                    # Validate local configuration before allocating cluster resources.
                    build_manifest(self.config.sandbox, self.name)
                    secret(self.config.model.api_key_env)
                    if self.config.publish.enabled:
                        github_repo(self.config.repository.url)
                        secret(self.config.publish.github_token_env)
                    for server in self.config.mcp_servers:
                        for env in [*server.env_from.values(), *server.headers_from_env.values()]:
                            secret(env)
                    output = self.config.workflow.output_dir / self.sid
                    output.mkdir(parents=True, exist_ok=False)
                    report["artifacts"] = str(output)
                    async with httpx.AsyncClient(timeout=20, trust_env=False) as http:
                        advisor = Advisor(http)
                        advisories = []
                        for cve in sorted(set(m.upper() for m in CVE_PATTERN.findall(text))):
                            await emit("progress", {"message": f"Looking up {cve}"})
                            record = await advisor.lookup(cve)
                            advisories.append(record)
                            report["advisories"] = advisories
                            if not record["reviewed"]:
                                raise AdvisoryError(record["reason"] + " " + record["url"])
                        await emit("progress", {"message": f"Creating Sandbox {self.name}"})
                        await sandbox.create()
                        for command in self.config.workflow.bootstrap_commands:
                            await emit("progress", {"message": "Bootstrapping sandbox toolchain"})
                            (await sandbox.run(command)).checked()
                        (await sandbox.run("command -v git && command -v python3")).checked()
                        await emit("progress", {"message": "Cloning repository"})
                        repo = self.config.repository
                        sha = await checkout_repository(sandbox, self.config, self.branch)
                        report["base_sha"] = sha
                        async with MCPTools(self.config.mcp_servers) as mcp:
                            agent = CodingAgent(self.config, sandbox, advisor, mcp, emit)
                            report["summary"] = await agent.solve(text, advisories)
                        report["advisories"] = list(advisor.records.values())
                        await emit("progress", {"message": "Saving change snapshot"})
                        change = await snapshot(sandbox, self.config, sha)
                        (output / "changes.patch").write_bytes(change.patch)
                        report["patch"] = str(output / "changes.patch")
                        report["tree"] = change.tree
                        if change.patch:
                            for command in self.config.workflow.verification_commands:
                                await emit("progress", {"message": f"Verifying: {command}"})
                                result = await sandbox.run(command, cwd=repo.workdir)
                                evidence = {
                                    "command": command,
                                    "exit_code": result.exit_code,
                                    "stdout": result.stdout,
                                    "stderr": result.stderr,
                                    "truncated": result.truncated,
                                }
                                report["verification"].append(evidence)
                                await emit("verification", evidence)
                                if result.exit_code:
                                    raise AgentError(
                                        "Verification failed; patch saved, publication blocked"
                                    )
                            # Publish exactly the checked tree; reject modifications made by tests.
                            current = await sandbox.run(
                                "git add -A && git write-tree", cwd=repo.workdir
                            )
                            if current.checked().stdout.strip() != change.tree:
                                raise AgentError(
                                    "Verification changed repository files; publication blocked"
                                )
                        else:
                            await emit(
                                "progress",
                                {"message": "No file changes detected; skipping verification"},
                            )
                        if change.patch and self.config.publish.enabled:
                            await emit("progress", {"message": "Publishing draft PR"})
                            title = self.config.publish.title_prefix + text.splitlines()[0][:100]
                            evidence = (
                                report["summary"]
                                + "\n\nWorkflow verification:\n"
                                + "\n".join(
                                    f"- `{check['command']}`: exit {check['exit_code']}"
                                    for check in report["verification"]
                                )
                            )
                            if report["advisories"]:
                                evidence += "\n\nAdvisories:\n" + "\n".join(
                                    "- " + item["url"] for item in report["advisories"]
                                )
                            report["pr_url"] = await publish(
                                self.config, change, sha, self.branch, title, evidence, emit
                            )
                        report["status"] = "complete" if change.patch else "no_changes"
            except BaseException as exc:
                report["status"] = (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                )
                report["error"] = str(exc) or type(exc).__name__
                raise
            finally:
                self.stage = "finished"

                # Cleanup lives outside the workflow timeout and survives cancellation.
                async def cleanup():
                    # A disconnected event consumer must not prevent resource deletion.
                    with suppress(Exception):
                        await emit("progress", {"message": f"Cleaning up Sandbox {self.name}"})
                    try:
                        await sandbox.destroy()
                        report["cleanup"] = "complete"
                    except Exception as exc:
                        report["cleanup"] = "failed"
                        report["cleanup_error"] = str(exc)
                        with suppress(Exception):
                            await emit(
                                "cleanup_error",
                                {
                                    "message": f"Cleanup failed for {self.name}: {exc}",
                                    "namespace": self.config.sandbox.namespace,
                                },
                            )

                cleanup_task = asyncio.create_task(cleanup())
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    await cleanup_task
                    raise
                finally:
                    if output:
                        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
                    self.active = None
            if report.get("cleanup") == "failed":
                raise AgentError(
                    f"Workflow finished, but Sandbox cleanup failed. See {output}/result.json"
                )
            await emit("result", report)
            return report
