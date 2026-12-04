from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from k8s_coding_agent.advisory import Advisor
from k8s_coding_agent.agent import CodingAgent, build_adk_model
from k8s_coding_agent.errors import AdvisoryError, AgentError
from k8s_coding_agent.mcp import MCPTools
from k8s_coding_agent.sandbox import CommandResult


class FakeLlm(BaseLlm):
    model: str = "fake-model"
    responses: list[list[LlmResponse]] = []
    requests: list[LlmRequest] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.requests.append(llm_request)
        batch = self.responses.pop(0)
        for item in batch:
            yield item


def test_build_adk_model_configures_prefix_and_headers(config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret-key")
    config.model.api_key_env = "OPENAI_API_KEY"
    config.model.api_key_prefix = "apikey "
    config.model.headers = {"User-Agent": "test-ua"}
    llm = build_adk_model(config.model)
    assert llm.model == f"openai/{config.model.model}"
    assert llm._additional_args["api_base"] == "https://api.openai.com/v1"
    assert llm._additional_args["api_key"] == "unused"
    assert llm._additional_args["extra_headers"] == {
        "User-Agent": "test-ua",
        "Authorization": "apikey secret-key",
    }


async def test_agent_streams_tokens_and_executes_tools(config):
    fake = FakeLlm(
        responses=[
            [
                LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="sandbox_exec", args={"command": "ls"}
                            )
                        ],
                    )
                )
            ],
            [
                LlmResponse(
                    partial=True,
                    content=types.Content(role="model", parts=[types.Part.from_text(text="All ")]),
                ),
                LlmResponse(
                    partial=True,
                    content=types.Content(role="model", parts=[types.Part.from_text(text="done")]),
                ),
                LlmResponse(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text="All done")]
                    )
                ),
            ],
        ]
    )
    sandbox = AsyncMock()
    sandbox.run.return_value = CommandResult(0, "file.py", "")
    events = []

    async def emit(event, data):
        events.append((event, data))

    agent = CodingAgent(config, sandbox, Advisor(None), MCPTools([]), emit, model=fake)
    assert await agent.solve("Fix", []) == "All done"
    sandbox.run.assert_awaited_once_with("ls", cwd=config.repository.workdir)
    assert [data["text"] for event, data in events if event == "token"] == ["All ", "done"]
    assert any(event == "tool_start" and data["name"] == "sandbox_exec" for event, data in events)


async def test_advisory_failure_is_fatal_not_a_tool_retry(config):
    fake = FakeLlm(
        responses=[
            [
                LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="cve_advisor", args={"cve": "CVE-2024-12345"}
                            )
                        ],
                    )
                )
            ]
        ]
    )
    advisor = AsyncMock()
    advisor.lookup.side_effect = AdvisoryError("sources disagree")
    agent = CodingAgent(config, AsyncMock(), advisor, MCPTools([]), AsyncMock(), model=fake)
    with pytest.raises(AdvisoryError):
        await agent.solve("Investigate", [])
    assert len(fake.requests) == 1


async def test_turn_limit(config):
    config.workflow.max_turns = 1
    fake = FakeLlm(
        responses=[
            [
                LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_function_call(
                                name="sandbox_exec", args={"command": "ls"}
                            )
                        ],
                    )
                )
            ],
            [
                LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text="Done")])
                )
            ],
        ]
    )
    sandbox = AsyncMock()
    sandbox.run.return_value = CommandResult(0, "file.py", "")
    agent = CodingAgent(config, sandbox, Advisor(None), MCPTools([]), AsyncMock(), model=fake)
    with pytest.raises(AgentError, match="Maximum coding turns"):
        await agent.solve("Fix", [])
