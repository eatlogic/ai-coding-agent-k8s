"""Official A2A SDK adapter for the sandbox coding workflow (A2A 1.0)."""

import asyncio
import hmac
import json
from contextlib import asynccontextmanager, suppress

from a2a.helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    Part,
    Role,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils.errors import InvalidParamsError
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Value
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Config, secret
from .workflow import Conversation


class CodingAgentExecutor(AgentExecutor):
    """Translate workflow events into SDK task events; the SDK owns task state."""

    def __init__(self, config: Config, conversation_factory=Conversation):
        self.config = config
        self.conversation_factory = conversation_factory
        self.active: dict[str, asyncio.Task] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        text = context.get_user_input().strip()
        if not context.message or context.message.role != Role.ROLE_USER or not text:
            raise InvalidParamsError(message="A non-empty user text message is required")
        if any(part.WhichOneof("content") != "text" for part in context.message.parts):
            raise InvalidParamsError(message="Only text message parts are supported")
        if text == "/cancel":
            raise InvalidParamsError(message="Use the A2A CancelTask method to cancel a task")

        task = context.current_task or new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        def message(value: str):
            return updater.new_agent_message([Part(text=value)])

        async def emit(event: str, data: dict):
            if event == "token":
                value = data.get("text", "")
            elif event == "progress":
                value = data.get("message", "")
            elif event in {"tool_start", "verification", "published_branch", "cleanup_error"}:
                value = f"[{event}] {json.dumps(data)}"
            else:
                return
            await updater.start_work(message(value))

        try:
            await updater.start_work(message("Starting coding workflow"))
            conversation = self.conversation_factory(self.config)
            # Keep workflow cancellation separate from the SDK's event producer so
            # CancelTask can await sandbox cleanup without waiting on that producer.
            worker = asyncio.create_task(conversation.turn(text, progress=emit))
            self.active[task.id] = worker
            report = await worker
            summary = report.get("summary") or report.get("message") or str(report.get("status"))
            if report.get("pr_url"):
                summary += f"\n\nDraft PR: {report['pr_url']}"
            await updater.add_artifact([Part(text=summary)], name="summary", last_chunk=True)
            await updater.add_artifact(
                [Part(data=ParseDict(report, Value()))], name="result", last_chunk=True
            )
            await updater.complete(message(summary))
        except asyncio.CancelledError:
            # Conversation.turn finishes its cleanup before propagating cancellation.
            with suppress(Exception):
                await updater.cancel(message("Task canceled; sandbox cleanup attempted."))
            raise
        except Exception as exc:
            await updater.failed(message(str(exc) or type(exc).__name__))
        finally:
            self.active.pop(task.id, None)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if worker := self.active.get(context.task_id):
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        # execute() emits the terminal update; the SDK also closes out a task
        # whose execution finished concurrently with cancellation.

    async def close(self) -> None:
        workers = list(self.active.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def build_agent_card(public_url: str, config: Config, *, authenticated: bool = False) -> AgentCard:
    card = AgentCard(
        name="k8s-coding-agent",
        description="Code, verify, and optionally open draft PRs in isolated Kubernetes sandboxes.",
        version="0.1.0",
        supported_interfaces=[
            AgentInterface(
                url=public_url.rstrip("/") + "/a2a",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        capabilities=AgentCapabilities(streaming=True),
        skills=[
            AgentSkill(
                id="code-and-verify",
                name="Code, Verify, and Open Draft PR",
                description=(
                    f"Clone {config.repository.url} (base: {config.repository.base_branch}), "
                    "implement changes, run verification, save a patch, and optionally open a PR."
                ),
                tags=["coding", "kubernetes", "sandbox", "github", "cve"],
                examples=["Fix the parser bug for empty input and add a regression test."],
            )
        ],
    )
    if authenticated:
        card.security_schemes["bearer"].CopyFrom(
            SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="Bearer"))
        )
        card.security_requirements.append(SecurityRequirement(schemes={"bearer": StringList()}))
    return card


class BearerAuthMiddleware:
    """Protect RPC without buffering SSE or intercepting SDK protocol handling."""

    def __init__(self, app, token: str | None):
        self.app = app
        self.token = token.encode() if token is not None else None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/a2a" and self.token:
            authorization = dict(scope["headers"]).get(b"authorization", b"")
            scheme, _, value = authorization.partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(value, self.token):
                response = JSONResponse(
                    {"error": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_a2a_app(
    config: Config,
    *,
    public_url: str = "http://localhost:8080",
    auth_token_env: str | None = None,
    conversation_factory=Conversation,
) -> Starlette:
    """Expose only A2A JSON-RPC, Agent Card discovery, and health checks."""
    token = secret(auth_token_env) if auth_token_env else None
    card = build_agent_card(public_url, config, authenticated=token is not None)
    executor = CodingAgentExecutor(config, conversation_factory)
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await executor.close()
            await handler.aclose()

    async def healthz(request):
        return JSONResponse({"status": "ok"})

    return Starlette(
        lifespan=lifespan,
        middleware=[Middleware(BearerAuthMiddleware, token=token)],
        routes=[
            *create_agent_card_routes(card),
            *create_jsonrpc_routes(handler, rpc_url="/a2a", shutdown_grace_period=1),
            Route("/healthz", healthz, methods=["GET"]),
        ],
    )
