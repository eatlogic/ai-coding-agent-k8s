"""Publish immutable Git objects via GitHub API; tokens never enter the sandbox."""

import base64
import hashlib
import re
import shlex
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from .config import Config, secret
from .errors import AgentError


@dataclass
class Snapshot:
    tree: str
    patch: bytes
    files: list[dict]


async def snapshot(sandbox, config: Config, base_sha: str) -> Snapshot:
    cwd = config.repository.workdir
    tree = (await sandbox.run("git add -A && git write-tree", cwd=cwd)).checked().stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree) or len(tree) != len(base_sha):
        raise AgentError("Invalid repository tree")
    # Encode binary patch output before crossing the text command transport.
    script = (
        "import base64,subprocess; "
        f"p=subprocess.check_output(['git','diff','--binary','--no-ext-diff','--no-textconv',"
        f"{base_sha!r},{tree!r}]); print(base64.b64encode(p).decode())"
    )
    result = (
        await sandbox.run(
            "python3 -c " + shlex.quote(script), cwd=cwd, limit=config.workflow.max_patch_bytes * 2
        )
    ).checked()
    if result.truncated:
        raise AgentError("Patch exceeds output limit; refusing partial export")
    patch = base64.b64decode(result.stdout.strip(), validate=True)
    if len(patch) > config.workflow.max_patch_bytes:
        raise AgentError("Patch exceeds workflow.max_patch_bytes")
    files = []
    if config.publish.enabled and patch:
        result = (
            await sandbox.run(
                f"git diff --raw -z --no-renames --no-abbrev {base_sha} {tree}",
                cwd=cwd,
                limit=config.workflow.max_patch_bytes,
            )
        ).checked()
        if result.truncated:
            raise AgentError("File list exceeds output limit")
        fields = result.stdout.split("\0")
        for i in range(0, len(fields) - 1, 2):
            metadata, path = fields[i : i + 2]
            old_mode, mode, _, blob, status = metadata.split()
            old_mode = old_mode.removeprefix(":")
            if len(files) >= config.workflow.max_publish_files:
                raise AgentError("Too many changed files for publication")
            if status == "D":
                if old_mode not in {"100644", "100755", "120000"}:
                    raise AgentError("Submodule changes require manual publication")
                files.append({"path": path, "mode": old_mode, "type": "blob", "sha": None})
                continue
            if mode not in {"100644", "100755", "120000"}:
                raise AgentError("Submodule changes require manual publication")
            script = (
                "import base64,subprocess; "
                f"print(base64.b64encode(subprocess.check_output(['git','cat-file','blob',"
                f"{blob!r}])).decode())"
            )
            output = (
                await sandbox.run(
                    "python3 -c " + shlex.quote(script),
                    cwd=cwd,
                    limit=config.workflow.max_patch_bytes * 2,
                )
            ).checked()
            if output.truncated:
                raise AgentError("Blob exceeds publication limit")
            content = base64.b64decode(output.stdout.strip(), validate=True)
            if len(blob) == 40:
                digest = hashlib.sha1
            elif len(blob) == 64:
                digest = hashlib.sha256
            else:
                raise AgentError("Unexpected Git blob object ID length")
            expected = digest(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
            if expected != blob:
                raise AgentError("Git blob content did not match its object ID")
            files.append(
                {
                    "path": path,
                    "mode": mode,
                    "type": "blob",
                    "content_base64": base64.b64encode(content).decode(),
                }
            )
    return Snapshot(tree, patch, files)


def github_repo(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.removesuffix(".git").strip("/")
    if parsed.hostname != "github.com" or not re.fullmatch(r"[\w.-]+/[\w.-]+", path):
        raise AgentError("Draft PR publication currently requires a github.com repository URL")
    return path


async def publish(
    config: Config, snapshot: Snapshot, base_sha: str, branch: str, title: str, evidence: str, emit
) -> str:
    repo = github_repo(config.repository.url)
    token = secret(config.publish.github_token_env)
    async with httpx.AsyncClient(
        base_url=f"https://api.github.com/repos/{repo}/",
        timeout=30,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    ) as http:

        async def request(method, path, body=None):
            response = await http.request(method, path, json=body)
            if response.is_error:
                raise AgentError(f"GitHub {method} {path} failed (HTTP {response.status_code})")
            return response.json()

        base = await request("GET", f"git/commits/{base_sha}")
        entries = []
        for file in snapshot.files:
            entry = dict(file)
            if "content_base64" in entry:
                blob = await request(
                    "POST",
                    "git/blobs",
                    {
                        "content": entry.pop("content_base64"),
                        "encoding": "base64",
                    },
                )
                entry["sha"] = blob["sha"]
            entries.append(entry)
        tree = await request(
            "POST", "git/trees", {"base_tree": base["tree"]["sha"], "tree": entries}
        )
        if tree["sha"] != snapshot.tree:
            raise AgentError(
                "Published tree differs from verified snapshot; no branch or PR created"
            )
        commit = await request(
            "POST",
            "git/commits",
            {
                "message": title,
                "tree": tree["sha"],
                "parents": [base_sha],
            },
        )
        await request(
            "POST",
            "git/refs",
            {
                "ref": f"refs/heads/{branch}",
                "sha": commit["sha"],
            },
        )
        await emit("published_branch", {"repository": repo, "branch": branch})
        try:
            pr = await request(
                "POST",
                "pulls",
                {
                    "title": title,
                    "head": branch,
                    "base": config.repository.base_branch,
                    "body": evidence,
                    "draft": True,
                },
            )
        except Exception as exc:
            raise AgentError(
                f"Branch {branch} was created in {repo}, but PR creation failed; "
                "the branch remains for recovery"
            ) from exc
        return pr["html_url"]
