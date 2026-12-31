"""Keep GitHub authentication on the orchestrator."""

import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Config
from .errors import AgentError
from .sandbox import Sandbox, process

GITHUB_URL = re.compile(r"https://github\.com/[a-z0-9_.-]+/[a-z0-9_.-]+/?", re.I)


async def checkout_repository(sandbox: Sandbox, config: Config, branch: str) -> str:
    repo = config.repository
    token = os.getenv(config.publish.github_token_env)
    if not token or not GITHUB_URL.fullmatch(repo.url):
        return await sandbox.checkout(repo.url, repo.base_branch, branch, repo.workdir)

    with TemporaryDirectory(prefix="agent-checkout-") as directory:
        root = Path(directory)
        pack, sha = await fetch_pack(
            root, repo.url, repo.base_branch, token, config.sandbox.command_timeout_seconds
        )
        await sandbox.import_pack(pack, repo.workdir, repo.base_branch, branch, sha)
        return sha


async def fetch_pack(
    root: Path, url: str, base: str, token: str, deadline: int
) -> tuple[Path, str]:
    """Clone one revision without a working tree or persistent credentials."""
    askpass = root / "askpass"
    askpass.write_text('#!/bin/sh\nprintf "%s\\n" "$CHECKOUT_TOKEN"\n')
    askpass.chmod(0o700)
    # Ignore inherited Git settings, including URL rewrites, tracing and credential helpers.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": str(askpass),
        "CHECKOUT_TOKEN": token,
    }
    bare = root / "repo.git"
    result = await process(
        [
            "git",
            "-c",
            "credential.username=x-access-token",
            "-c",
            "http.followRedirects=false",
            "clone",
            "--bare",
            "--depth=1",
            "--single-branch",
            "--no-tags",
            "--branch",
            base,
            "--",
            url,
            str(bare),
        ],
        env=env,
        timeout=deadline,
    )
    if result.exit_code:
        raise AgentError("GitHub clone failed. Check repository access, token and base branch.")

    # Read the branch explicitly so a tag with the same name cannot replace it.
    del env["CHECKOUT_TOKEN"]
    result = await process(
        ["git", "-C", str(bare), "rev-parse", "--verify", f"refs/heads/{base}^{{commit}}"],
        env=env,
        timeout=deadline,
    )
    sha = result.checked().stdout.strip()
    packs = list((bare / "objects/pack").glob("*.pack"))
    if len(packs) != 1 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise AgentError("Expected one Git pack and a valid GitHub commit SHA")
    return packs[0], sha
