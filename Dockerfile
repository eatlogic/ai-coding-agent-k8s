FROM python:3.12-slim

ARG KUBECTL_VERSION=v1.32.3
ARG TARGETARCH=amd64

LABEL org.opencontainers.image.source="https://github.com/eatlogic/ai-coding-agent-k8s" \
      org.opencontainers.image.description="Streaming Python AI coding agent running isolated workflows on Kubernetes SIGs Agent Sandbox" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git \
    && curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" -o /usr/local/bin/kubectl \
    && chmod +x /usr/local/bin/kubectl \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin agent \
    && mkdir -p /workspace /artifacts \
    && chown -R agent:agent /app /workspace /artifacts

USER agent
WORKDIR /workspace
EXPOSE 8080

ENTRYPOINT ["k8s-coding-agent"]
CMD ["--config", "/config/agent.yaml"]
