import sys

import pytest

from k8s_coding_agent.config import MCPConfig
from k8s_coding_agent.errors import AgentError
from k8s_coding_agent.mcp import MCPTools


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "server.py"
    path.write_text("""
from mcp.server.fastmcp import FastMCP
mcp = FastMCP("test")
@mcp.tool()
def echo(message: str) -> str:
    return message
@mcp.tool()
def hidden() -> str:
    return "should not be offered"
mcp.run(transport="stdio")
""")
    return MCPConfig(
        name="test",
        transport="stdio",
        command=sys.executable,
        args=[str(path)],
        allowed_tools=["echo"],
    )


async def test_real_stdio_protocol_and_allowlist(server):
    async with MCPTools([server]) as mcp:
        assert list(mcp.routes) == ["mcp_test_echo"]
        result = await mcp.call("mcp_test_echo", {"message": "hello"})
        assert result["content"][0]["text"] == "hello"
        assert not result.get("isError")


async def test_unknown_allowed_tool_fails_setup(server):
    server.allowed_tools = ["missing"]
    with pytest.raises(AgentError, match="does not expose"):
        async with MCPTools([server]):
            pytest.fail("entered invalid setup")
