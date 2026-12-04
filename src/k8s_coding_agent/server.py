"""Launch the A2A server. Tasks are submitted through A2A clients only."""

import argparse
import sys
from pathlib import Path

import uvicorn

from .a2a import create_a2a_app
from .config import load_config
from .errors import AgentError
from .sandbox import build_manifest


def parser():
    root = argparse.ArgumentParser(description="A2A coding agent on Kubernetes Agent Sandbox")
    root.add_argument("--config", type=Path, default=Path("agent.yaml"))
    root.add_argument("--host", default="0.0.0.0")
    root.add_argument("--port", type=int, default=8080)
    root.add_argument("--public-url", help="Externally reachable base URL for Agent Card discovery")
    root.add_argument("--auth-token-env", help="Environment variable holding the A2A Bearer token")
    return root


def main():
    args = parser().parse_args()
    try:
        config = load_config(args.config)
        build_manifest(config.sandbox, "coding-preview")
        host = "localhost" if args.host in {"0.0.0.0", "::"} else args.host
        if ":" in host:
            host = f"[{host}]"
        app = create_a2a_app(
            config,
            public_url=args.public_url or f"http://{host}:{args.port}",
            auth_token_env=args.auth_token_env,
        )
        # Bound connection draining so lifespan shutdown can cancel workflows
        # and finish sandbox cleanup within the pod's termination grace period.
        uvicorn.run(app, host=args.host, port=args.port, timeout_graceful_shutdown=5)
    except (AgentError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
