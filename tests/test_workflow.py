import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from k8s_coding_agent import workflow
from k8s_coding_agent.errors import AdvisoryError, AgentError
from k8s_coding_agent.publish import Snapshot
from k8s_coding_agent.sandbox import CommandResult


@pytest.fixture
def runtime(monkeypatch):
    sandbox = AsyncMock()
    monkeypatch.setattr(workflow, "checkout_repository", AsyncMock(return_value="a" * 40))
    sandbox.run.return_value = CommandResult(0, "b" * 40, "")
    monkeypatch.setattr(workflow, "Sandbox", lambda *args: sandbox)
    monkeypatch.setattr(workflow.CodingAgent, "solve", AsyncMock(return_value="Fixed and tested."))
    snap = AsyncMock(return_value=Snapshot("b" * 40, b"patch data", []))
    monkeypatch.setattr(workflow, "snapshot", snap)
    publisher = AsyncMock(return_value="https://github.com/example/project/pull/1")
    monkeypatch.setattr(workflow, "publish", publisher)
    return sandbox, snap, publisher


async def test_success_exports_and_cleans_up(config, runtime):
    sandbox, _, publisher = runtime
    events = []

    async def emit(event, data):
        events.append(event)

    conversation = workflow.Conversation(config)
    result = await conversation.turn("Fix a bug", emit)
    assert result["status"] == "complete" and result["cleanup"] == "complete"
    assert (
        config.workflow.output_dir / conversation.sid / "changes.patch"
    ).read_bytes() == b"patch data"
    sandbox.destroy.assert_awaited_once()
    publisher.assert_not_awaited()
    assert events[-1] == "result"
    with pytest.raises(AgentError, match="closed"):
        await conversation.turn("again")


async def test_failed_verification_never_publishes(config, runtime, monkeypatch):
    sandbox, _, publisher = runtime
    config.publish.enabled = True
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    async def run(command, **kwargs):
        return CommandResult(1 if command == "pytest -q" else 0, "test output", "")

    sandbox.run.side_effect = run
    conversation = workflow.Conversation(config)
    with pytest.raises(AgentError, match="Verification failed"):
        await conversation.turn("Fix a bug")
    publisher.assert_not_awaited()
    sandbox.destroy.assert_awaited_once()
    path = config.workflow.output_dir / conversation.sid
    assert (path / "changes.patch").exists()
    assert json.loads((path / "result.json").read_text())["verification"][0]["exit_code"] == 1


async def test_verification_mutation_blocks_publish(config, runtime):
    sandbox, _, publisher = runtime
    sandbox.run.return_value = CommandResult(0, "c" * 40, "")
    with pytest.raises(AgentError, match="changed repository"):
        await workflow.Conversation(config).turn("Fix a bug")
    publisher.assert_not_awaited()


async def test_publish_after_checks(config, runtime, monkeypatch):
    sandbox, _, publisher = runtime
    config.publish.enabled = True
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    result = await workflow.Conversation(config).turn("Fix a bug")
    assert result["pr_url"].endswith("/pull/1")
    publisher.assert_awaited_once()
    sandbox.destroy.assert_awaited_once()


async def test_no_changes_no_pr(config, runtime, monkeypatch):
    _, snap, publisher = runtime
    config.publish.enabled = True
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    snap.return_value = Snapshot("b" * 40, b"", [])
    result = await workflow.Conversation(config).turn("Review")
    assert result["status"] == "no_changes"
    publisher.assert_not_awaited()


async def test_partial_create_is_cleaned_up(config, runtime):
    sandbox, _, publisher = runtime
    sandbox.create.side_effect = AgentError("readiness timeout")
    with pytest.raises(AgentError, match="readiness"):
        await workflow.Conversation(config).turn("Fix a bug")
    sandbox.destroy.assert_awaited_once()
    publisher.assert_not_awaited()


async def test_cancel_waits_for_cleanup(config, runtime, monkeypatch):
    sandbox, _, publisher = runtime
    entered = asyncio.Event()

    async def solve(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(workflow.CodingAgent, "solve", solve)
    conversation = workflow.Conversation(config)
    task = asyncio.create_task(conversation.turn("Fix a bug"))
    await entered.wait()
    await conversation.cancel()
    assert task.cancelled()
    sandbox.destroy.assert_awaited_once()
    publisher.assert_not_awaited()
    report = json.loads((config.workflow.output_dir / conversation.sid / "result.json").read_text())
    assert report["status"] == "cancelled" and report["cleanup"] == "complete"


async def test_cleanup_failure_is_reported(config, runtime):
    sandbox, _, _ = runtime
    sandbox.destroy.side_effect = AgentError("cluster unavailable")
    conversation = workflow.Conversation(config)
    with pytest.raises(AgentError, match="cleanup failed"):
        await conversation.turn("Fix a bug")
    report = json.loads((config.workflow.output_dir / conversation.sid / "result.json").read_text())
    assert report["cleanup"] == "failed" and "cluster unavailable" in report["cleanup_error"]


async def test_broken_consumer_still_cleans_up(config, runtime):
    sandbox, _, _ = runtime

    async def emit(*args):
        raise BrokenPipeError("UI disconnected")

    with pytest.raises(BrokenPipeError):
        await workflow.Conversation(config).turn("Fix a bug", emit)
    sandbox.destroy.assert_awaited_once()


async def test_unreviewed_cve_stops_before_allocation(config, runtime, monkeypatch):
    sandbox, _, publisher = runtime
    monkeypatch.setattr(
        workflow.Advisor,
        "lookup",
        AsyncMock(
            return_value={
                "reviewed": False,
                "reason": "Manual review required",
                "url": "https://www.cve.org/",
            }
        ),
    )
    with pytest.raises(AdvisoryError, match="Manual"):
        await workflow.Conversation(config).turn("Fix CVE-2024-12345")
    sandbox.create.assert_not_awaited()
    publisher.assert_not_awaited()
