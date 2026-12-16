ARG BASE_IMAGE=ghcr.io/astral-sh/uv:python3.12-bookworm-slim
FROM ${BASE_IMAGE}

# Ensure a non-root sandbox user (UID/GID 1000) exists regardless of base image
RUN if ! getent group 1000 >/dev/null 2>&1; then groupadd -g 1000 sandbox; fi \
    && if ! id -u 1000 >/dev/null 2>&1; then useradd -u 1000 -g 1000 -m -s /bin/sh sandbox; fi \
    && mkdir -p /opt/sandbox /workspace \
    && chown 1000:1000 /workspace

# Install immutable zero-dependency JSON-RPC tool agent
COPY --chmod=555 rpc_agent.py /opt/sandbox/rpc_agent.py

ENV HOME=/tmp \
    CI=true \
    TERM=dumb \
    PYTHONUNBUFFERED=1 \
    SANDBOX_WORKSPACE=/workspace

USER 1000:1000
WORKDIR /workspace

ENTRYPOINT ["sleep", "infinity"]
