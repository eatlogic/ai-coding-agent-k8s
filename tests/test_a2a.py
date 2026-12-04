import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.client.errors import A2AError
from a2a.helpers import get_message_text, new_text_message
from a2a.types import CancelTaskRequest, GetTaskRequest, Part, Role, SendMessageRequest, TaskState
from google.protobuf.json_format import MessageToDict

from k8s_coding_agent.a2a import create_a2a_app
from k8s_coding_agent.errors import AgentError


class FakeConversation:
    def __init__(self, config, *, error=None, block=False):
        self.error = error
        self.block = block
        self.started = asyncio.Event()
        self.cleaned = asyncio.Event()
        self.tasks_received = []

    async def turn(self, text, progress=None):
        self.tasks_received.append(text)
        try:
            await progress("progress", {"message": "Cloning repository"})
            await progress("token", {"text": "Working..."})
            self.started.set()
            if self.block:
                await asyncio.Event().wait()
            if self.error:
                raise self.error
            return {
                "session": "abc123",
                "status": "complete",
                "summary": "Implemented feature and tests.",
                "pr_url": "https://github.com/example/repo/pull/42",
            }
        finally:
            # Model cleanup that takes at least one event-loop iteration.
            await asyncio.sleep(0)
            self.cleaned.set()


@asynccontextmanager
async def clients(config, *, factory=FakeConversation, streaming=True, token=None):
    app = create_a2a_app(
        config, public_url="http://test", conversation_factory=factory, auth_token_env=token
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            client = await create_client(
                "http://test", ClientConfig(httpx_client=http, streaming=streaming)
            )
            yield http, client


def request(text="Fix bug", **kwargs):
    return SendMessageRequest(message=new_text_message(text, role=Role.ROLE_USER, **kwargs))


def last_task(events):
    return next(event.task for event in reversed(events) if event.HasField("task"))


async def test_discovery_and_removed_endpoints(config):
    async with clients(config) as (http, _):
        assert (await http.get("/healthz")).json() == {"status": "ok"}
        card = (await http.get("/.well-known/agent-card.json")).json()
        assert card["name"] == "k8s-coding-agent"
        assert card["supportedInterfaces"] == [
            {"url": "http://test/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ]
        assert card["capabilities"]["streaming"] is True
        for path in ("/", "/chat", "/run", "/.well-known/agent.json"):
            assert (
                await http.post(path, json={})
                if path != "/.well-known/agent.json"
                else await http.get(path)
            ).status_code == 404


async def test_sdk_send_get_and_terminal_cancel(config):
    conv = FakeConversation(config)
    async with clients(config, factory=lambda _: conv, streaming=False) as (_, client):
        task = last_task([event async for event in client.send_message(request("Write Go tests"))])
        assert task.status.state == TaskState.TASK_STATE_COMPLETED
        assert "pull/42" in get_message_text(task.status.message)
        assert {a.name for a in task.artifacts} == {"summary", "result"}
        report = next(a for a in task.artifacts if a.name == "result")
        assert MessageToDict(report.parts[0].data)["session"] == "abc123"
        assert conv.tasks_received == ["Write Go tests"]
        got = await client.get_task(GetTaskRequest(id=task.id))
        assert got.id == task.id
        assert got.status.state == TaskState.TASK_STATE_COMPLETED
        with pytest.raises(A2AError, match="[Cc]ancel"):
            await client.cancel_task(CancelTaskRequest(id=task.id))
        assert (await client.get_task(GetTaskRequest(id=task.id))).status.state == (
            TaskState.TASK_STATE_COMPLETED
        )


async def test_sdk_stream_and_context(config):
    async with clients(config) as (_, client):
        events = [event async for event in client.send_message(request(context_id="chat-123"))]
        assert events[0].HasField("task")
        task_id = events[0].task.id
        updates = [event.status_update for event in events if event.HasField("status_update")]
        assert any(get_message_text(e.status.message) == "Working..." for e in updates)
        assert updates[-1].status.state == TaskState.TASK_STATE_COMPLETED
        assert all(e.task_id == task_id and e.context_id == "chat-123" for e in updates)
        assert sum(e.HasField("artifact_update") for e in events) == 2
        got = await client.get_task(GetTaskRequest(id=task_id))
        assert got.status.state == TaskState.TASK_STATE_COMPLETED
        # Each new task remains an isolated workflow, even within one context.
        again = [event async for event in client.send_message(request(context_id="chat-123"))]
        assert again[0].task.id != task_id


async def test_cancel_active_task_waits_for_cleanup(config):
    conv = FakeConversation(config, block=True)
    async with clients(config, factory=lambda _: conv, streaming=False) as (_, client):
        req = request()
        req.configuration.return_immediately = True
        task = last_task([event async for event in client.send_message(req)])
        await asyncio.wait_for(conv.started.wait(), timeout=2)
        canceled = await asyncio.wait_for(client.cancel_task(CancelTaskRequest(id=task.id)), 2)
        assert conv.cleaned.is_set()
        assert canceled.status.state == TaskState.TASK_STATE_CANCELED
        got = await client.get_task(GetTaskRequest(id=task.id))
        assert got.status.state == TaskState.TASK_STATE_CANCELED


async def test_failure(config):
    async with clients(
        config,
        factory=lambda cfg: FakeConversation(cfg, error=AgentError("Sandbox boom")),
        streaming=False,
    ) as (_, client):
        task = last_task([event async for event in client.send_message(request())])
        assert task.status.state == TaskState.TASK_STATE_FAILED
        assert "Sandbox boom" in get_message_text(task.status.message)


async def test_shutdown_cleans_active_workflow(config):
    conv = FakeConversation(config, block=True)
    async with clients(config, factory=lambda _: conv, streaming=False) as (_, client):
        req = request()
        req.configuration.return_immediately = True
        _ = [event async for event in client.send_message(req)]
        await asyncio.wait_for(conv.started.wait(), 2)
    assert conv.cleaned.is_set()


async def test_auth_and_sdk_validation(config, monkeypatch):
    monkeypatch.setenv("A2A_AUTH_TOKEN", "top-secret")
    async with clients(config, token="A2A_AUTH_TOKEN", streaming=False) as (http, client):
        card = (await http.get("/.well-known/agent-card.json")).json()
        assert card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"] == "Bearer"
        res = await http.post("/a2a", json={})
        assert res.status_code == 401
        assert res.headers["www-authenticate"] == "Bearer"
        http.headers["Authorization"] = "Bearer wrong"
        assert (await http.post("/a2a", json={})).status_code == 401
        http.headers["Authorization"] = "Bearer top-secret"
        assert last_task([event async for event in client.send_message(request())]).id
        for body in (
            {"jsonrpc": "2.0", "id": 1, "method": "tasks/send", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "missing"}},
        ):
            res = await http.post("/a2a", json=body, headers={"A2A-Version": "1.0"})
            assert "error" in res.json()
        for text in (" ", "/cancel"):
            with pytest.raises(A2AError, match="text message|CancelTask"):
                _ = [event async for event in client.send_message(request(text))]
        res = await http.post("/a2a", content="{", headers={"A2A-Version": "1.0"})
        assert "error" in json.loads(res.content)


async def test_nontext_input_rejected_before_allocating_workflow(config):
    created = []

    def factory(cfg):
        created.append(cfg)
        return FakeConversation(cfg)

    async with clients(config, factory=factory, streaming=False) as (_, client):
        req = request()
        req.message.parts.append(Part(url="https://example.com/file.txt"))
        with pytest.raises(A2AError, match="Only text"):
            _ = [event async for event in client.send_message(req)]
        assert not created


async def test_cancel_does_not_affect_other_tasks(config):
    created = []

    def factory(cfg):
        conv = FakeConversation(cfg, block=True)
        created.append(conv)
        return conv

    async with clients(config, factory=factory, streaming=False) as (_, client):
        task_ids = []
        for _ in range(2):
            req = request()
            req.configuration.return_immediately = True
            task_ids.append(last_task([e async for e in client.send_message(req)]).id)
        await asyncio.wait_for(asyncio.gather(*(c.started.wait() for c in created)), 2)
        await asyncio.wait_for(client.cancel_task(CancelTaskRequest(id=task_ids[0])), 2)
        assert created[0].cleaned.is_set()
        assert not created[1].cleaned.is_set()
        assert (await client.get_task(GetTaskRequest(id=task_ids[1]))).status.state == (
            TaskState.TASK_STATE_WORKING
        )
    assert created[1].cleaned.is_set()
