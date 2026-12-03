"""MCP lifecycle is owned by the workflow's task (required by AnyIO scopes)."""

import asyncio
import os
import re
from contextlib import AsyncExitStack
from datetime import timedelta

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from .config import MCPConfig, secret
from .errors import AgentError


class MCPTools:
    def __init__(self, configs: list[MCPConfig]):
        self.configs = configs
        self.stack = AsyncExitStack()
        self.schemas: list[dict] = []
        self.routes: dict[str, tuple] = {}

    async def __aenter__(self):
        try:
            for config in self.configs:
                if config.transport == "stdio":
                    env = {
                        k: os.environ[k]
                        for k in ("PATH", "HOME", "LANG", "SYSTEMROOT")
                        if k in os.environ
                    }
                    env.update(config.env)
                    env.update({key: secret(value) for key, value in config.env_from.items()})
                    params = StdioServerParameters(
                        command=config.command, args=config.args, env=env
                    )
                    read, write = await self.stack.enter_async_context(stdio_client(params))
                else:
                    headers = {k: secret(v) for k, v in config.headers_from_env.items()}
                    read, write, _ = await self.stack.enter_async_context(
                        streamablehttp_client(
                            config.url,
                            headers=headers,
                            timeout=timedelta(seconds=config.timeout_seconds),
                        )
                    )
                session = await self.stack.enter_async_context(
                    ClientSession(
                        read, write, read_timeout_seconds=timedelta(seconds=config.timeout_seconds)
                    )
                )
                await session.initialize()
                cursor = None
                seen = set()
                discovered = set()
                while True:
                    page = await session.list_tools(cursor=cursor)
                    for tool in page.tools:
                        discovered.add(tool.name)
                        if tool.name not in config.allowed_tools:
                            continue
                        name = f"mcp_{config.name}_{tool.name}"
                        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or name in self.routes:
                            raise AgentError(f"Unsupported or duplicate MCP tool name: {name}")
                        self.routes[name] = (session, tool.name, config.timeout_seconds)
                        self.schemas.append(
                            {
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "description": tool.description or name,
                                    "parameters": tool.inputSchema,
                                },
                            }
                        )
                    cursor = page.nextCursor
                    if not cursor:
                        break
                    if cursor in seen:
                        raise AgentError("MCP returned a repeated pagination cursor")
                    seen.add(cursor)
                missing = set(config.allowed_tools) - discovered
                if missing:
                    raise AgentError(
                        f"MCP {config.name} does not expose configured tools: {missing}"
                    )
            return self
        except BaseException:
            await self.stack.aclose()
            raise

    async def __aexit__(self, *exc):
        return await self.stack.__aexit__(*exc)

    async def call(self, name: str, arguments: dict) -> dict:
        session, original, timeout = self.routes[name]
        async with asyncio.timeout(timeout):
            result = await session.call_tool(original, arguments=arguments)
        return result.model_dump(mode="json", exclude_none=True)
