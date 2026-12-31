import os
import subprocess
from unittest.mock import AsyncMock

import pytest

from k8s_coding_agent import checkout
from k8s_coding_agent import sandbox as sandbox_module
from k8s_coding_agent.errors import AgentError
from k8s_coding_agent.sandbox import CommandResult, Sandbox, process


@pytest.mark.parametrize("token,host", [("", "github.com"), ("secret", "github.com.example")])
async def test_direct_clone(config, monkeypatch, token, host):
    monkeypatch.setenv("GITHUB_TOKEN", token)
    repo = config.repository
    repo.url = f"https://{host}/example/project.git"
    sandbox = AsyncMock()
    await checkout.checkout_repository(sandbox, config, "fix")
    sandbox.checkout.assert_awaited_once_with(repo.url, repo.base_branch, "fix", repo.workdir)
    sandbox.import_pack.assert_not_awaited()


async def test_clone_failure_hides_credentials(config, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "sensitive")
    clone = AsyncMock(return_value=CommandResult(128, "", "sensitive"))
    monkeypatch.setattr(checkout, "process", clone)
    with pytest.raises(AgentError, match="GitHub clone failed") as error:
        await checkout.checkout_repository(AsyncMock(), config, "fix")
    assert "sensitive" not in str(error.value)
    assert "sensitive" not in str(clone.call_args.args)


async def test_shallow_checkout(config, tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "working tree"
    config.repository.workdir = str(target)
    monkeypatch.setenv("GITHUB_TOKEN", "test-only-secret")

    def git(directory, *args):
        return subprocess.check_output(["git", "-C", directory, *args], text=True).strip()

    source.mkdir()
    git(source, "init", "-b", "main")
    for revision in ("old", "current"):
        (source / "file").write_text(revision)
        git(source, "add", "file")
        git(
            source,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            revision,
        )

    async def local_git(args, **kwargs):
        if "clone" in args:
            assert args[-2] == config.repository.url
            args[-2] = source.as_uri()
        return await process(args, **kwargs)

    async def local_exec(args, **kwargs):
        assert "test-only-secret" not in str(args)
        assert args[0] == "kubectl"
        return await process(
            args[args.index("--") + 1 :], env={"PATH": os.environ["PATH"]}, **kwargs
        )

    monkeypatch.setattr(checkout, "process", local_git)
    sandbox = Sandbox(config.sandbox, "test")
    sandbox.pod = "local"
    monkeypatch.setattr(sandbox_module, "process", local_exec)
    sha = await checkout.checkout_repository(sandbox, config, "ai/fix")
    assert sha == git(source, "rev-parse", "HEAD")
    assert git(target, "branch", "--show-current") == "ai/fix"
    assert git(target, "rev-list", "--count", "HEAD") == "1"
    assert git(target, "remote") == ""
    assert git(target, "status", "--porcelain") == ""
    assert (target / "file").read_text() == "current"
    assert "test-only-secret" not in (target / ".git/config").read_text()
