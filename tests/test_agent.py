from unittest.mock import AsyncMock

import pytest

from k8s_coding_agent.advisory import Advisor
from k8s_coding_agent.agent import CodingAgent
from k8s_coding_agent.errors import AdvisoryError, AgentError
from k8s_coding_agent.mcp import MCPTools
from k8s_coding_agent.sandbox import CommandResult


async def test_agent_executes_tools_and_sends_results(config):
    model = AsyncMock()
    model.complete.side_effect = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {
                        "name": "sandbox_exec",
                        "arguments": '{"command":"ls"}',
                    },
                }
            ],
        },
        {"role": "assistant", "content": "Done"},
    ]
    sandbox = AsyncMock()
    sandbox.run.return_value = CommandResult(0, "file.py", "")
    agent = CodingAgent(config, sandbox, model, Advisor(None), MCPTools([]), AsyncMock())
    assert await agent.solve("Fix", []) == "Done"
    sandbox.run.assert_awaited_once_with("ls", cwd=config.repository.workdir)
    messages = model.complete.call_args.args[0]
    assert any(m["role"] == "tool" and "file.py" in m["content"] for m in messages)


async def test_advisory_failure_is_fatal_not_a_tool_retry(config):
    model = AsyncMock()
    model.complete.return_value = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "1",
                "function": {"name": "cve_advisor", "arguments": '{"cve":"CVE-2024-12345"}'},
            }
        ],
    }
    advisor = AsyncMock()
    advisor.lookup.side_effect = AdvisoryError("sources disagree")
    agent = CodingAgent(config, AsyncMock(), model, advisor, MCPTools([]), AsyncMock())
    with pytest.raises(AdvisoryError):
        await agent.solve("Investigate", [])
    assert model.complete.await_count == 1


async def test_turn_limit(config):
    config.workflow.max_turns = 1
    model = AsyncMock()
    model.complete.return_value = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "1",
                "function": {"name": "missing", "arguments": "{}"},
            }
        ],
    }
    agent = CodingAgent(config, AsyncMock(), model, Advisor(None), MCPTools([]), AsyncMock())
    with pytest.raises(AgentError, match="Maximum"):
        await agent.solve("Fix", [])
