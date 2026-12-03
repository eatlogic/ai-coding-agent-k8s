import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError

from k8s_coding_agent.config import Config, SandboxConfig, load_config
from k8s_coding_agent.errors import AgentError
from k8s_coding_agent.sandbox import (
    RUN_LABEL,
    RUNNER,
    CommandResult,
    Sandbox,
    build_manifest,
    process,
)


def test_annotation_merge_and_customization(tmp_path):
    original = build_manifest(SandboxConfig(), "original")
    original["metadata"]["uid"] = "stale"
    original["status"] = {"ready": True}
    original["spec"]["podTemplate"]["metadata"]["annotations"] = {"keep": "yes", "replace": "old"}
    original["spec"]["podTemplate"]["spec"]["volumes"] = [{"name": "work", "emptyDir": {}}]
    path = tmp_path / "sandbox.yaml"
    path.write_text(yaml.safe_dump(original))
    config = SandboxConfig(
        manifest=path,
        namespace="team",
        pod_annotations={
            "replace": "new",
            "consul.hashicorp.com/connect-inject": "true",
        },
        annotations={"owner": "team"},
    )
    result = build_manifest(config, "new-run")
    assert result["metadata"]["name"] == "new-run"
    assert result["metadata"]["namespace"] == "team"
    assert "uid" not in result["metadata"] and "status" not in result
    assert result["metadata"]["annotations"]["owner"] == "team"
    template = result["spec"]["podTemplate"]
    assert template["metadata"]["annotations"] == {
        "keep": "yes",
        "replace": "new",
        "consul.hashicorp.com/connect-inject": "true",
    }
    assert template["spec"]["volumes"] == [{"name": "work", "emptyDir": {}}]
    assert result["spec"]["shutdownPolicy"] == "Delete"
    assert yaml.safe_load(path.read_text()) == original


@pytest.mark.parametrize(
    "image",
    [
        "ubuntu:latest",
        "registry.k8s.io/agent-sandbox.evil/python-runtime-sandbox:v1",
        "registry.k8s.io/agent-sandbox/python-runtime-sandbox",
        "registry.k8s.io/agent-sandbox/router:v1",
    ],
)
def test_image_restriction(image):
    with pytest.raises(ValidationError):
        SandboxConfig(image=image)


def test_custom_init_container_cannot_bypass_policy(tmp_path):
    manifest = build_manifest(SandboxConfig(), "run")
    manifest["spec"]["podTemplate"]["spec"]["initContainers"] = [
        {"name": "bad", "image": "ubuntu:latest"}
    ]
    path = tmp_path / "sandbox.yaml"
    path.write_text(yaml.safe_dump(manifest))
    with pytest.raises(AgentError, match="upstream"):
        build_manifest(SandboxConfig(manifest=path), "run")


def test_allowed_image_prefixes_and_branch_prefix(config):
    sc = SandboxConfig(
        image="ghcr.io/eatlogic/coding-sandbox-go:latest",
        allowed_image_prefixes=["ghcr.io/eatlogic/coding-sandbox-go"],
    )
    manifest = build_manifest(sc, "custom-run")
    assert manifest["spec"]["podTemplate"]["spec"]["containers"][0]["image"] == (
        "ghcr.io/eatlogic/coding-sandbox-go:latest"
    )
    with pytest.raises(ValidationError):
        SandboxConfig(
            image="ghcr.io/eatlogic/coding-sandbox-go",
            allowed_image_prefixes=["ghcr.io/eatlogic/coding-sandbox-go"],
        )
    data = config.model_dump()
    data["repository"]["branch_prefix"] = "test-branch-"
    loaded = Config.model_validate(data)
    assert loaded.repository.branch_prefix == "test-branch-"


def test_relative_paths_and_unknown_keys(config, tmp_path):
    data = config.model_dump(mode="json")
    data["sandbox"]["manifest"] = "sandbox.yaml"
    data["workflow"]["output_dir"] = "out"
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    loaded = load_config(path)
    assert loaded.sandbox.manifest == tmp_path / "sandbox.yaml"
    assert loaded.workflow.output_dir == tmp_path / "out"
    data["sandbox"]["namesapce"] = "typo"
    with pytest.raises(ValidationError):
        Config.model_validate(data)


@pytest.mark.parametrize("url", ["file:///tmp/repo", "https://token@github.com/x/y", "-bad"])
def test_repository_url_validation(config, url):
    data = config.model_dump()
    data["repository"]["url"] = url
    with pytest.raises(ValidationError):
        Config.model_validate(data)


async def test_bounded_process_drains_both_pipes():
    result = await process(
        [sys.executable, "-c", "import sys; print('x'*200000); print('y'*200000,file=sys.stderr)"],
        timeout=10,
        limit=1024,
    )
    assert result.exit_code == 0 and result.truncated
    assert len(result.stdout) == len(result.stderr) == 1024


async def test_host_timeout():
    with pytest.raises(TimeoutError):
        await process([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.05)


async def test_remote_runner_timeout(tmp_path):
    result = await process(
        [sys.executable, "-c", RUNNER, "sleep 10 & wait", str(tmp_path), "0.1"], timeout=5
    )
    assert result.exit_code == 124
    assert "timed out" in result.stderr


async def test_create_discovers_owned_pod():
    sandbox = Sandbox(SandboxConfig(), "test-run")
    sandbox.kubectl = AsyncMock(
        side_effect=[
            CommandResult(0, "{}", ""),
            CommandResult(0, "", ""),
            CommandResult(0, json.dumps({"metadata": {"uid": "owned"}}), ""),
            CommandResult(
                0,
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": "actual-pod",
                                    "ownerReferences": [{"uid": "owned", "controller": True}],
                                }
                            }
                        ]
                    }
                ),
                "",
            ),
        ]
    )
    await sandbox.create()
    assert sandbox.pod == "actual-pod"


async def test_cleanup_refuses_unowned_resource():
    sandbox = Sandbox(SandboxConfig(), "run")
    sandbox.attempted = True
    sandbox.kubectl = AsyncMock(
        return_value=CommandResult(
            0, json.dumps({"metadata": {"labels": {RUN_LABEL: "other"}}}), ""
        )
    )
    with pytest.raises(AgentError, match="ownership"):
        await sandbox.destroy()
    assert sandbox.kubectl.await_count == 1


async def test_cancelled_process_is_reaped():
    task = asyncio.create_task(
        process([sys.executable, "-c", "import time; time.sleep(10)"], timeout=20)
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
