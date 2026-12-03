"""Strict, file-based configuration; secrets are referenced by environment name."""

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import AgentError

# Runtime images published by the upstream project, not controllers or routers.
IMAGE_TAG_OR_DIGEST = r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]*|@sha256:[a-f0-9]{64})"
IMAGE_PATTERN = re.compile(
    r"registry\.k8s\.io/agent-sandbox/(?:python-runtime-sandbox|sandboxd)"
    + IMAGE_TAG_OR_DIGEST
    + r"\Z"
)
IMAGE_REPO_PATTERN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*\Z")


def validate_image(image: str, allowed_prefixes: list[str] | None = None) -> str:
    if IMAGE_PATTERN.fullmatch(image):
        return image
    for prefix in allowed_prefixes or ():
        if re.fullmatch(re.escape(prefix) + IMAGE_TAG_OR_DIGEST, image):
            return image
    raise ValueError(
        "Use an upstream registry.k8s.io/agent-sandbox runtime image "
        "(or configured allowed_image_prefixes) with tag/digest"
    )


def secret(name: str | None) -> str | None:
    if name is None:
        return None
    value = os.getenv(name)
    if not value:
        raise AgentError(f"Required environment variable {name} is not set")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelConfig(StrictModel):
    model: str = Field(min_length=1)
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str | None = "OPENAI_API_KEY"
    api_key_prefix: str = "Bearer "
    headers: dict[str, str] = Field(default_factory=dict)
    headers_from_env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=120, gt=0)
    max_output_tokens: int = Field(default=4096, gt=0)
    parameters: dict[str, Any] = Field(default_factory=dict)

    @field_validator("parameters")
    @classmethod
    def reserved_parameters(cls, value):
        if set(value) & {"model", "messages", "tools", "stream", "n", "tool_choice"}:
            raise ValueError(
                "parameters cannot override model, messages, tools, stream, n, tool_choice"
            )
        return value


class SandboxConfig(StrictModel):
    namespace: str = Field(default="sandbox", pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
    context: str | None = None
    api_version: Literal["agents.x-k8s.io/v1alpha1", "agents.x-k8s.io/v1beta1"] = (
        "agents.x-k8s.io/v1beta1"
    )
    image: str = "registry.k8s.io/agent-sandbox/python-runtime-sandbox:v0.1.0"
    allowed_image_prefixes: list[str] = Field(default_factory=list)
    manifest: Path | None = None
    container: str = "workspace"
    runtime_class: str | None = None
    annotations: dict[str, str] = Field(default_factory=dict)
    pod_annotations: dict[str, str] = Field(default_factory=dict)
    labels: dict[str, str] = Field(default_factory=dict)
    resources: dict[str, dict[str, str]] = Field(
        default_factory=lambda: {
            "requests": {"cpu": "250m", "memory": "512Mi"},
            "limits": {"cpu": "2", "memory": "4Gi"},
        }
    )
    startup_timeout_seconds: int = Field(default=300, gt=0)
    command_timeout_seconds: int = Field(default=300, gt=0)
    cleanup_timeout_seconds: int = Field(default=60, gt=0)
    ttl_seconds: int = Field(default=7200, ge=60)
    max_output_bytes: int = Field(default=100_000, ge=1024)

    @field_validator("allowed_image_prefixes")
    @classmethod
    def check_allowed_image_prefixes(cls, value: list[str]) -> list[str]:
        for prefix in value:
            if not IMAGE_REPO_PATTERN.fullmatch(prefix):
                raise ValueError(f"Invalid image repository prefix: {prefix!r}")
        return value

    @model_validator(mode="after")
    def check_image(self):
        validate_image(self.image, self.allowed_image_prefixes)
        return self


class RepositoryConfig(StrictModel):
    url: str
    base_branch: str = "main"
    branch_prefix: str = "ai-coding/"
    workdir: str = "/tmp/workspace"

    @field_validator("url")
    @classmethod
    def repo_url(cls, value):
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("repository.url must be HTTPS without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("repository.url cannot contain a query or fragment")
        return value

    @field_validator("base_branch", "branch_prefix")
    @classmethod
    def branch(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", value) or ".." in value:
            raise ValueError("Invalid branch name or prefix")
        return value

    @field_validator("workdir")
    @classmethod
    def directory(cls, value):
        if not value.startswith("/") or value == "/" or ".." in value.split("/"):
            raise ValueError("workdir must be an absolute sandbox directory other than /")
        return value


class MCPConfig(StrictModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,24}$")
    transport: Literal["stdio", "streamable_http"]
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    env_from: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers_from_env: dict[str, str] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=60, gt=0)

    @model_validator(mode="after")
    def transport_fields(self):
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio MCP requires command")
        if self.transport == "streamable_http" and not self.url:
            raise ValueError("streamable_http MCP requires url")
        return self


class WorkflowConfig(StrictModel):
    max_turns: int = Field(default=30, ge=1, le=200)
    timeout_seconds: int = Field(default=3600, gt=0)
    bootstrap_commands: list[str] = Field(default_factory=list)
    verification_commands: list[str] = Field(min_length=1)
    instructions: str = ""
    output_dir: Path = Path("artifacts")
    max_patch_bytes: int = Field(default=10_000_000, gt=0)
    max_publish_files: int = Field(default=100, gt=0)


class PublishConfig(StrictModel):
    enabled: bool = False
    github_token_env: str = "GITHUB_TOKEN"
    title_prefix: str = "AI coding: "


class Config(StrictModel):
    model: ModelConfig
    repository: RepositoryConfig
    workflow: WorkflowConfig
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    publish: PublishConfig = Field(default_factory=PublishConfig)
    mcp_servers: list[MCPConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_servers(self):
        names = [s.name for s in self.mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError("MCP server names must be unique")
        if self.sandbox.ttl_seconds <= self.workflow.timeout_seconds:
            raise ValueError("sandbox.ttl_seconds must exceed workflow.timeout_seconds")
        return self


def load_config(path: Path) -> Config:
    try:
        config = Config.model_validate(yaml.safe_load(path.read_text()))
        if config.sandbox.manifest and not config.sandbox.manifest.is_absolute():
            config.sandbox.manifest = path.resolve().parent / config.sandbox.manifest
        if not config.workflow.output_dir.is_absolute():
            config.workflow.output_dir = path.resolve().parent / config.workflow.output_dir
        return config
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise AgentError(f"Invalid configuration: {exc}") from exc
