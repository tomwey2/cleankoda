"""Development-only local subprocess sandbox driver with scrubbed env and POSIX rlimits."""

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import shutil
import sys
import tempfile
from uuid import uuid4

from cleankoda.sandbox.drivers.base import SandboxDriver, exchange_rpc_over_stdio
from cleankoda.shared.limits import (
    MAX_FILE_BYTES,
    MAX_OUTPUT_BYTES,
    RPC_OUTER_TIMEOUT_GRACE_S,
    SAFE_LOCAL_ENV_ALLOWLIST,
)
from cleankoda.shared.models import (
    IsolationLevel,
    NetworkPolicy,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)
from cleankoda.shared.protocol import RpcRequest, RpcResponse

try:
    import resource as _posix_resource
except ImportError:  # pragma: no cover - non-POSIX platforms
    _posix_resource = None

DEFAULT_RPC_AGENT_SCRIPT = Path(__file__).resolve().parent.parent / "rpc_agent.py"


def _build_scrubbed_env(workspace_dir: str) -> dict[str, str]:
    """Construct a completely scrubbed environment with zero Control Plane secrets."""
    env: dict[str, str] = {}
    for key in SAFE_LOCAL_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    env["HOME"] = workspace_dir
    env["CI"] = "true"
    env["TERM"] = "dumb"
    env["PYTHONUNBUFFERED"] = "1"
    env["SANDBOX_WORKSPACE"] = workspace_dir
    env["SANDBOX_MAX_OUTPUT_BYTES"] = str(MAX_OUTPUT_BYTES)
    env["SANDBOX_MAX_FILE_BYTES"] = str(MAX_FILE_BYTES)
    return env


def _make_preexec_rlimits(timeout_s: float) -> Callable[[], None] | None:
    """Create a POSIX preexec_fn applying conservative resource limits to the child."""
    if _posix_resource is None:
        return None

    res_mod = _posix_resource
    cpu_limit = max(2, int(timeout_s) + 2)
    fsize_limit = 64 * 1024 * 1024  # 64 MiB max single file write

    def _apply() -> None:
        for limit_const, soft_val in (
            (res_mod.RLIMIT_CPU, cpu_limit),
            (res_mod.RLIMIT_FSIZE, fsize_limit),
        ):
            try:
                _, hard = res_mod.getrlimit(limit_const)
                target = soft_val if hard == res_mod.RLIM_INFINITY else min(soft_val, hard)
                res_mod.setrlimit(limit_const, (target, hard))
            except (OSError, ValueError):
                continue

    return _apply


class LocalProcessSandboxDriver(SandboxDriver):
    """Dev-only local process driver (explicitly marked PROCESS_DEV_ONLY, never silent fallback)."""

    def __init__(self, rpc_agent_script: Path | None = None) -> None:
        self._rpc_agent_script: Path = (rpc_agent_script or DEFAULT_RPC_AGENT_SCRIPT).resolve()
        self._ephemeral_dirs: dict[str, Path] = {}

    @property
    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.PROCESS_DEV_ONLY

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        sandbox_id = f"sbx-dev-{uuid4().hex[:8]}"
        if spec.ephemeral_workspace or spec.host_workspace_path is None:
            workspace_dir = Path(tempfile.mkdtemp(prefix=f"cleankoda-{sandbox_id}-")).resolve()
            self._ephemeral_dirs[sandbox_id] = workspace_dir
            ephemeral = True
        else:
            workspace_dir = spec.host_workspace_path.resolve()
            ephemeral = False

        return SandboxHandle(
            sandbox_id=sandbox_id,
            backend="local_process",
            isolation_level=self.isolation_level,
            state=SandboxState.ASSIGNED,
            image_id=spec.image_id or "host",
            network_policy=NetworkPolicy.NONE,
            workspace_path=str(workspace_dir),
            runtime_ref=str(workspace_dir),
            ephemeral_workspace=ephemeral,
        )

    async def execute_rpc(self, handle: SandboxHandle, request: RpcRequest) -> RpcResponse:
        if handle.state == SandboxState.DESTROYED:
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                error=f"Sandbox '{handle.sandbox_id}' has already been destroyed.",
            )

        scrubbed_env = _build_scrubbed_env(handle.workspace_path)
        preexec = _make_preexec_rlimits(request.timeout_s)

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(self._rpc_agent_script),
            cwd=handle.workspace_path,
            env=scrubbed_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=preexec,
        )
        outer_timeout = request.timeout_s + RPC_OUTER_TIMEOUT_GRACE_S
        return await exchange_rpc_over_stdio(
            proc=proc,
            request=request,
            outer_timeout_s=outer_timeout,
            kill_group_on_timeout=True,
        )

    async def destroy(self, handle: SandboxHandle) -> None:
        if handle.state == SandboxState.DESTROYED:
            return
        ephemeral_dir = self._ephemeral_dirs.pop(handle.sandbox_id, None)
        if ephemeral_dir is not None and ephemeral_dir.exists():
            await asyncio.to_thread(shutil.rmtree, ephemeral_dir, True)
        handle.state = SandboxState.DESTROYED

    async def cleanup_orphans(self) -> int:
        removed = 0
        for sandbox_id in list(self._ephemeral_dirs.keys()):
            ephemeral_dir = self._ephemeral_dirs.pop(sandbox_id, None)
            if ephemeral_dir is not None and ephemeral_dir.exists():
                await asyncio.to_thread(shutil.rmtree, ephemeral_dir, True)
                removed += 1
        return removed
