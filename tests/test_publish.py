import base64
import importlib
import json
import shlex
import subprocess
from unittest.mock import AsyncMock

import httpx
import pytest

from k8s_coding_agent.errors import AgentError
from k8s_coding_agent.publish import Snapshot, snapshot
from k8s_coding_agent.sandbox import process

module = importlib.import_module("k8s_coding_agent.publish")


class LocalTestSandbox:
    """Test-only transport using a temporary Git repository, never a production backend."""

    async def run(self, command, *, cwd, limit=100_000):
        return await process(
            ["sh", "-c", f"cd {shlex.quote(cwd)} && {command}"], timeout=10, limit=limit
        )


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
async def test_snapshot_roundtrips_binary_modes_symlinks_deletions(config, tmp_path, object_format):
    repo = tmp_path / f"repo-{object_format}"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

    git("init", f"--object-format={object_format}", "-q")
    (repo / "deleted.txt").write_text("delete me")
    (repo / "updated.txt").write_text("old\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    sha = git("rev-parse", "HEAD")
    (repo / "deleted.txt").unlink()
    (repo / "updated.txt").write_text("new\n")
    (repo / "binary.bin").write_bytes(bytes(range(256)))
    (repo / "script.sh").write_text("#!/bin/sh\nexit 0\n")
    (repo / "script.sh").chmod(0o755)
    (repo / "link").symlink_to("updated.txt")
    config.repository.workdir = str(repo)
    config.publish.enabled = True
    result = await snapshot(LocalTestSandbox(), config, sha)
    assert b"GIT binary patch" in result.patch
    files = {item["path"]: item for item in result.files}
    assert files["deleted.txt"]["sha"] is None
    assert files["script.sh"]["mode"] == "100755"
    assert files["link"]["mode"] == "120000"
    assert base64.b64decode(files["binary.bin"]["content_base64"]) == bytes(range(256))
    git("reset", "--hard", sha)
    git("clean", "-fd")
    (
        await process(
            ["git", "-C", str(repo), "apply", "--binary", "--index"], data=result.patch, timeout=10
        )
    ).checked()
    assert git("write-tree") == result.tree


@pytest.fixture
def github(config, monkeypatch):
    config.publish.enabled = True
    monkeypatch.setenv("GITHUB_TOKEN", "secret-never-in-sandbox")
    requests = []
    state = {"tree": "b" * 40, "pr_status": 201}

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer secret-never-in-sandbox"
        path = request.url.path
        if path.endswith("git/commits/" + "a" * 40):
            return httpx.Response(200, json={"tree": {"sha": "c" * 40}})
        if path.endswith("git/blobs"):
            return httpx.Response(201, json={"sha": "d" * 40})
        if path.endswith("git/trees"):
            return httpx.Response(201, json={"sha": state["tree"]})
        if path.endswith("git/commits"):
            return httpx.Response(201, json={"sha": "e" * 40})
        if path.endswith("git/refs"):
            return httpx.Response(201, json={})
        if path.endswith("pulls"):
            return httpx.Response(
                state["pr_status"], json={"html_url": "https://github.com/x/y/pull/1"}
            )
        pytest.fail(path)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )
    return requests, state


def change():
    return Snapshot(
        "b" * 40,
        b"patch",
        [{"path": "hello.txt", "mode": "100644", "type": "blob", "content_base64": "aGVsbG8="}],
    )


async def test_publish_is_draft_and_uses_verified_parent(config, github):
    requests, _ = github
    emit = AsyncMock()
    result = await module.publish(
        config, change(), "a" * 40, "ai-coding/test", "Fix", "Evidence", emit
    )
    assert result.endswith("/pull/1")
    commit = next(r for r in requests if r.url.path.endswith("git/commits"))
    assert json.loads(commit.content)["parents"] == ["a" * 40]
    pr = json.loads(requests[-1].content)
    assert pr["draft"] is True and pr["base"] == "main"
    emit.assert_awaited_once()


async def test_tree_mismatch_prevents_branch_and_pr(config, github):
    requests, state = github
    state["tree"] = "f" * 40
    with pytest.raises(AgentError, match="differs"):
        await module.publish(config, change(), "a" * 40, "branch", "Fix", "Evidence", AsyncMock())
    assert not any(r.url.path.endswith(("git/refs", "pulls")) for r in requests)


async def test_pr_failure_reports_retained_branch(config, github):
    _, state = github
    state["pr_status"] = 403
    with pytest.raises(AgentError, match="branch remains"):
        await module.publish(
            config, change(), "a" * 40, "recover-me", "Fix", "Evidence", AsyncMock()
        )
