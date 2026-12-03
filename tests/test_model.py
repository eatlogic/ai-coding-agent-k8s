import json

import httpx
import pytest

from k8s_coding_agent.errors import AgentError
from k8s_coding_agent.model import Model


def stream(*choices):
    return (
        "".join("data: " + json.dumps({"choices": [c]}) + "\n\n" for c in choices)
        + "data: [DONE]\n\n"
    )


async def test_streamed_text_and_fragmented_tool_calls(config):
    content = stream(
        {"delta": {"content": "Working "}},
        {
            "delta": {
                "content": "now",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "function": {"name": "sandbox_exec", "arguments": '{"command":'},
                    }
                ],
            }
        },
        {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"ls"}'}}]}},
        {"delta": {}, "finish_reason": "tool_calls"},
    )
    events = []

    async def emit(event, data):
        events.append((event, data))

    def handler(request):
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, text=content, headers={"Content-Type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await Model(config.model, http).complete([], [], emit)
    assert result["content"] == "Working now"
    assert result["tool_calls"][0]["function"]["arguments"] == '{"command":"ls"}'
    assert [data["text"] for _, data in events] == ["Working ", "now"]


@pytest.mark.parametrize("ending", [None, "length", "content_filter", "tool_calls"])
async def test_incomplete_stream_fails(config, ending):
    content = stream({"delta": {"content": "partial"}, "finish_reason": ending})

    async def emit(*_):
        pass

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=content))
    ) as http:
        with pytest.raises(AgentError):
            await Model(config.model, http).complete([], [], emit)
