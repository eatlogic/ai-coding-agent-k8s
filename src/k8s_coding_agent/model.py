"""Streaming Chat Completions protocol, including fragmented function calls."""

import json

import httpx

from .config import ModelConfig, secret
from .errors import AgentError


class Model:
    def __init__(self, config: ModelConfig, http: httpx.AsyncClient):
        self.config = config
        self.http = http
        self.key = secret(config.api_key_env)

    async def complete(self, messages: list[dict], tools: list[dict], emit) -> dict:
        payload = {
            "model": self.config.model,
            "messages": messages,
            "tools": tools,
            "stream": True,
            "max_completion_tokens": self.config.max_output_tokens,
            **self.config.parameters,
        }
        headers = dict(self.config.headers)
        for header, env_name in self.config.headers_from_env.items():
            headers[header] = secret(env_name)
        if self.key:
            headers["Authorization"] = f"{self.config.api_key_prefix}{self.key}"
        content = ""
        calls: dict[int, dict] = {}
        finish = None
        size = 0
        try:
            async with self.http.stream(
                "POST",
                self.config.base_url.rstrip("/") + "/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.config.timeout_seconds,
            ) as response:
                if response.is_error:
                    body = (await response.aread()).decode("utf-8", errors="replace").strip()
                    snippet = body[:500]
                    raise AgentError(
                        f"Model stream failed (HTTP {response.status_code})"
                        + (f": {snippet}" if snippet else "")
                    )
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    size += len(data)
                    if size > 8_000_000:
                        raise AgentError("Model stream exceeded the response size limit")
                    event = json.loads(data)
                    if event.get("error"):
                        raise AgentError("Model endpoint reported an error in its stream")
                    for choice in event.get("choices", []):
                        if choice.get("index", 0) != 0:
                            continue
                        finish = choice.get("finish_reason") or finish
                        delta = choice.get("delta", {})
                        if token := delta.get("content"):
                            content += token
                            await emit("token", {"text": token})
                        for part in delta.get("tool_calls", []):
                            call = calls.setdefault(
                                part["index"],
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            call["id"] += part.get("id", "")
                            for field in ("name", "arguments"):
                                call["function"][field] += part.get("function", {}).get(field, "")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise AgentError(f"Model stream failed ({type(exc).__name__})") from None
        if finish not in {"stop", "tool_calls"}:
            raise AgentError(f"Model response incomplete (finish_reason={finish!r})")
        result = {"role": "assistant", "content": content or None}
        if calls:
            if finish != "tool_calls" or any(
                not call["id"] or not call["function"]["name"] for call in calls.values()
            ):
                raise AgentError("Incomplete model tool call")
            result["tool_calls"] = [calls[index] for index in sorted(calls)]
        elif finish == "tool_calls":
            raise AgentError("Model reported tool calls without any calls")
        return result
