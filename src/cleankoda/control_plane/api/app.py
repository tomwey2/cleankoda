"""FastAPI Control Plane Gateway exposing REST & Resumable SSE endpoints for Remote Execution."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import hashlib
import os
import secrets
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from cleankoda.config import AppConfig, get_version
from cleankoda.control_plane.policy import AuditLog, PolicyConfig, PolicyEngine
from cleankoda.control_plane.sandbox_manager import (
    SandboxLifecycleManager,
    SandboxManagerConfig,
    get_configured_warm_pool_size,
)
from cleankoda.control_plane.task_runner import ControlPlaneTaskRunner, LLMServiceFactory
from cleankoda.llm.credentials import CredentialsStore
from cleankoda.sandbox.drivers.base import SandboxDriver
from cleankoda.sandbox.drivers.factory import select_sandbox_driver
from cleankoda.shared.limits import (
    DEFAULT_REMOTE_WARM_POOL_SIZE,
    DEFAULT_RPC_TIMEOUT_S,
    MAX_RPC_TIMEOUT_S,
    MIN_RPC_TIMEOUT_S,
)
from cleankoda.shared.models import (
    AuditEntry,
    PoolStats,
    SandboxSpec,
    SandboxSummary,
    TaskSnapshot,
)
from cleankoda.shared.protocol import RpcMethod, RpcResponse

_KNOWN_PROVIDER_SECRETS = (
    "openai",
    "anthropic",
    "mistral",
    "google",
    "openrouter",
)


class TaskSubmitRequest(BaseModel):
    """HTTP payload for submitting a remote coding agent task."""

    prompt: str = Field(..., min_length=1)
    seed_files: dict[str, str] = Field(default_factory=dict)
    provider: str | None = None
    model: str | None = None
    max_tool_iterations: int = Field(default=25, ge=1, le=50)


class TaskSubmitResponse(BaseModel):
    """HTTP 202 response returned upon task acceptance."""

    task_id: str
    status: str
    stream_url: str


class SandboxClaimRequest(BaseModel):
    """HTTP payload for manually claiming an ephemeral sandbox."""

    owner: str = "api-client"
    image_id: str | None = None


class SandboxExecRequest(BaseModel):
    """HTTP payload for executing a shell command inside a claimed sandbox."""

    command: str = Field(..., min_length=1)
    timeout_s: float = Field(
        default=DEFAULT_RPC_TIMEOUT_S,
        ge=MIN_RPC_TIMEOUT_S,
        le=MAX_RPC_TIMEOUT_S,
    )


class SandboxWriteFileRequest(BaseModel):
    """HTTP payload for writing a UTF-8 file inside a claimed sandbox."""

    path: str = Field(..., min_length=1)
    content: str


def _collect_secret_fingerprints() -> dict[str, str]:
    """Return masked SHA-256 fingerprints proving secrets stay inside Control Plane only."""
    store = CredentialsStore.load()
    fingerprints: dict[str, str] = {}
    for provider in _KNOWN_PROVIDER_SECRETS:
        raw_key = store.get_key(provider)
        if raw_key:
            digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:8]
            fingerprints[provider] = f"configured(sha256:{digest})"
        else:
            fingerprints[provider] = "not_configured"
    return fingerprints


def _raise_if_policy_denied(response: RpcResponse) -> None:
    """Translate a Control Plane Policy Engine DENY into HTTP 403 Forbidden."""
    if not response.ok and response.exit_code == 126:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=response.error or "Blocked by Control Plane Policy Engine.",
        )


def create_control_plane_app(
    *,
    driver: SandboxDriver | None = None,
    manager_config: SandboxManagerConfig | None = None,
    policy_config: PolicyConfig | None = None,
    audit_log: AuditLog | None = None,
    base_config: AppConfig | None = None,
    llm_service_factory: LLMServiceFactory | None = None,
    api_token: str | None = None,
) -> FastAPI:
    """Create a FastAPI Control Plane Gateway with Warm Pool, Policy Engine, and Resumable SSE."""
    resolved_driver = driver or select_sandbox_driver()
    resolved_policy = PolicyEngine(config=policy_config, audit_log=audit_log)
    resolved_mgr_cfg = manager_config or SandboxManagerConfig(
        warm_pool_size=get_configured_warm_pool_size(default=DEFAULT_REMOTE_WARM_POOL_SIZE),
    )
    manager = SandboxLifecycleManager(
        driver=resolved_driver,
        policy_engine=resolved_policy,
        config=resolved_mgr_cfg,
    )
    task_runner = ControlPlaneTaskRunner(
        manager=manager,
        base_config=base_config,
        llm_service_factory=llm_service_factory,
    )
    configured_token = api_token if api_token is not None else os.getenv("CLEANKODA_API_TOKEN")

    async def verify_auth(authorization: str | None = Header(default=None)) -> None:
        if not configured_token:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid Bearer token.",
            )
        provided = authorization[len("Bearer ") :].strip()
        if not secrets.compare_digest(provided, configured_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API token.",
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        await manager.start()
        try:
            yield
        finally:
            await task_runner.shutdown()
            await manager.shutdown()

    app = FastAPI(
        title="cleankoda Control Plane Gateway",
        version=get_version(),
        lifespan=lifespan,
    )
    app.state.sandbox_manager = manager
    app.state.task_runner = task_runner
    app.state.policy_engine = resolved_policy

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": get_version(),
            "backend": resolved_driver.__class__.__name__,
            "isolation_level": resolved_driver.isolation_level.value,
            "network_policy": resolved_mgr_cfg.default_spec.network_policy.value,
            "idle_ttl_s": resolved_mgr_cfg.idle_ttl_s,
            "max_ttl_s": resolved_mgr_cfg.max_ttl_s,
            "control_plane_secret_fingerprints": _collect_secret_fingerprints(),
            "pool": manager.get_pool_stats().model_dump(),
        }

    # --- Autonomous Coding Tasks (REST + Resumable SSE) ---

    @app.post(
        "/api/v1/tasks",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=TaskSubmitResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def submit_task(body: TaskSubmitRequest) -> TaskSubmitResponse:
        snap = task_runner.submit_task(
            prompt=body.prompt,
            seed_files=body.seed_files,
            provider=body.provider,
            model=body.model,
            max_tool_iterations=body.max_tool_iterations,
        )
        return TaskSubmitResponse(
            task_id=snap.task_id,
            status=snap.status.value,
            stream_url=f"/api/v1/tasks/{snap.task_id}/stream",
        )

    @app.get(
        "/api/v1/tasks",
        response_model=list[TaskSnapshot],
        dependencies=[Depends(verify_auth)],
    )
    async def list_tasks(limit: int = Query(default=50, ge=1, le=200)) -> list[TaskSnapshot]:
        return task_runner.list_tasks(limit=limit)

    @app.get(
        "/api/v1/tasks/{task_id}",
        response_model=TaskSnapshot,
        dependencies=[Depends(verify_auth)],
    )
    async def get_task(task_id: str) -> TaskSnapshot:
        snap = task_runner.get_task(task_id)
        if snap is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        return snap

    @app.post(
        "/api/v1/tasks/{task_id}/cancel",
        response_model=TaskSnapshot,
        dependencies=[Depends(verify_auth)],
    )
    async def cancel_task(task_id: str) -> TaskSnapshot:
        snap = await task_runner.cancel_task(task_id)
        if snap is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        return snap

    @app.get(
        "/api/v1/tasks/{task_id}/stream",
        dependencies=[Depends(verify_auth)],
    )
    async def stream_task(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        hub = task_runner.get_event_hub(task_id)
        if hub is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")

        effective_after = after_seq
        if last_event_id is not None and last_event_id.strip().isdigit():
            effective_after = max(effective_after, int(last_event_id.strip()))

        async def _event_stream() -> AsyncGenerator[str, None]:
            async for event in hub.subscribe(after_seq=effective_after):
                yield event.to_sse()

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Direct Ephemeral Sandbox Lifecycle & Audited RPC Proxy ---

    @app.post(
        "/api/v1/sandboxes",
        status_code=status.HTTP_201_CREATED,
        response_model=SandboxSummary,
        dependencies=[Depends(verify_auth)],
    )
    async def claim_sandbox(body: SandboxClaimRequest) -> SandboxSummary:
        spec: SandboxSpec | None = None
        if body.image_id:
            spec = resolved_mgr_cfg.default_spec.model_copy(update={"image_id": body.image_id})
        return await manager.claim_sandbox(owner=body.owner, spec=spec)

    @app.get(
        "/api/v1/sandboxes",
        response_model=list[SandboxSummary],
        dependencies=[Depends(verify_auth)],
    )
    async def list_sandboxes(
        include_destroyed: bool = Query(default=False),
    ) -> list[SandboxSummary]:
        return manager.list_sandboxes(include_destroyed=include_destroyed)

    @app.get(
        "/api/v1/sandboxes/{sandbox_id}",
        response_model=SandboxSummary,
        dependencies=[Depends(verify_auth)],
    )
    async def get_sandbox(sandbox_id: str) -> SandboxSummary:
        summary = manager.get_sandbox(sandbox_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        return summary

    @app.post(
        "/api/v1/sandboxes/{sandbox_id}/exec",
        response_model=RpcResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def exec_in_sandbox(sandbox_id: str, body: SandboxExecRequest) -> RpcResponse:
        if manager.get_sandbox(sandbox_id) is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        resp = await manager.execute_rpc(
            sandbox_id,
            RpcMethod.EXEC_SHELL,
            {"command": body.command},
            timeout_s=body.timeout_s,
        )
        _raise_if_policy_denied(resp)
        return resp

    @app.get(
        "/api/v1/sandboxes/{sandbox_id}/files",
        response_model=RpcResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def list_sandbox_files(
        sandbox_id: str,
        path: str = Query(default="."),
    ) -> RpcResponse:
        if manager.get_sandbox(sandbox_id) is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        resp = await manager.execute_rpc(sandbox_id, RpcMethod.FS_LIST, {"path": path})
        _raise_if_policy_denied(resp)
        return resp

    @app.get(
        "/api/v1/sandboxes/{sandbox_id}/file",
        response_model=RpcResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def read_sandbox_file(
        sandbox_id: str,
        path: str = Query(..., min_length=1),
    ) -> RpcResponse:
        if manager.get_sandbox(sandbox_id) is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        resp = await manager.execute_rpc(sandbox_id, RpcMethod.FS_READ, {"path": path})
        _raise_if_policy_denied(resp)
        return resp

    @app.post(
        "/api/v1/sandboxes/{sandbox_id}/files",
        response_model=RpcResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def write_sandbox_file(
        sandbox_id: str,
        body: SandboxWriteFileRequest,
    ) -> RpcResponse:
        if manager.get_sandbox(sandbox_id) is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        resp = await manager.execute_rpc(
            sandbox_id,
            RpcMethod.FS_WRITE,
            {"path": body.path, "content": body.content},
        )
        _raise_if_policy_denied(resp)
        return resp

    @app.get(
        "/api/v1/sandboxes/{sandbox_id}/inspect",
        response_model=RpcResponse,
        dependencies=[Depends(verify_auth)],
    )
    async def inspect_sandbox(sandbox_id: str) -> RpcResponse:
        if manager.get_sandbox(sandbox_id) is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        return await manager.execute_rpc(sandbox_id, RpcMethod.SYS_INSPECT)

    @app.post(
        "/api/v1/sandboxes/{sandbox_id}/destroy",
        response_model=SandboxSummary,
        dependencies=[Depends(verify_auth)],
    )
    @app.delete(
        "/api/v1/sandboxes/{sandbox_id}",
        response_model=SandboxSummary,
        dependencies=[Depends(verify_auth)],
    )
    async def destroy_sandbox(sandbox_id: str) -> SandboxSummary:
        destroyed = await manager.destroy_sandbox(sandbox_id, reason="api_destroy")
        if destroyed is None:
            raise HTTPException(status_code=404, detail=f"Sandbox '{sandbox_id}' not found.")
        return destroyed

    # --- Warm Pool Telemetry & Policy Audit Trail ---

    @app.get(
        "/api/v1/pool",
        response_model=PoolStats,
        dependencies=[Depends(verify_auth)],
    )
    async def pool_stats() -> PoolStats:
        return manager.get_pool_stats()

    @app.get(
        "/api/v1/audit",
        response_model=list[AuditEntry],
        dependencies=[Depends(verify_auth)],
    )
    async def audit_entries(
        limit: int = Query(default=50, ge=1, le=500),
        sandbox_id: str | None = Query(default=None),
    ) -> list[AuditEntry]:
        return resolved_policy.audit_log.list_entries(limit=limit, sandbox_id=sandbox_id)

    return app
