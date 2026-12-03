"""CLI with immediate token output or newline-delimited JSON events."""

import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path

import httpx
import yaml

from .advisory import Advisor
from .config import load_config
from .errors import AgentError
from .sandbox import build_manifest
from .workflow import Conversation


def parser():
    root = argparse.ArgumentParser(description="Streaming coding agent on Kubernetes Agent Sandbox")
    commands = root.add_subparsers(dest="command", required=True)
    for name in ("run", "validate", "render-sandbox"):
        sub = commands.add_parser(name)
        sub.add_argument("--config", type=Path, default=Path("agent.yaml"))
        if name == "run":
            source = sub.add_mutually_exclusive_group(required=True)
            source.add_argument("--task")
            source.add_argument("--task-file", type=Path)
            sub.add_argument("--json", action="store_true", help="Stream NDJSON events to stdout")
    advisory = commands.add_parser("advisory")
    advisory.add_argument("cve")
    return root


async def execute(args):
    if args.command == "advisory":
        async with httpx.AsyncClient(timeout=20, trust_env=False) as http:
            print(json.dumps(await Advisor(http).lookup(args.cve), indent=2))
        return
    config = load_config(args.config)
    manifest = build_manifest(config.sandbox, "coding-preview")
    if args.command == "validate":
        print("Configuration and Sandbox manifest are valid (cluster and credentials not checked).")
        return
    if args.command == "render-sandbox":
        print(yaml.safe_dump(manifest, sort_keys=False))
        return

    async def emit(event, data):
        if args.json:
            print(json.dumps({"event": event, "data": data}), flush=True)
        elif event == "token":
            print(data["text"], end="", flush=True)
        elif event in {"progress", "cleanup_error"}:
            print("\n" + data["message"], file=sys.stderr, flush=True)
        elif event == "result":
            print(f"\nStatus: {data['status']}\nArtifacts: {data['artifacts']}")
            if data.get("pr_url"):
                print("Draft PR: " + data["pr_url"])

    task = args.task if args.task is not None else args.task_file.read_text()
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    try:
        loop.add_signal_handler(signal.SIGTERM, current.cancel)
    except NotImplementedError:
        pass
    await Conversation(config).turn(task, progress=emit)


def main():
    args = parser().parse_args()
    try:
        asyncio.run(execute(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("Cancelled; inspect result.json for cleanup status.", file=sys.stderr)
        raise SystemExit(130) from None
    except Exception as exc:
        message = (
            str(exc) if isinstance(exc, (AgentError, OSError)) else f"{type(exc).__name__}: {exc}"
        )
        if getattr(args, "json", False):
            print(json.dumps({"event": "error", "data": {"message": message}}), flush=True)
        else:
            print("Error: " + message, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
