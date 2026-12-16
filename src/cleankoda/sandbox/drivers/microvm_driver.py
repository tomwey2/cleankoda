"""Hardware-virtualized MicroVM sandbox driver adapter (Firecracker / E2B / Modal / Fly)."""

import asyncio
import time
from typing import Protocol, runtime_checkable
from uuid import uuid4

from cleankoda.sandbox.drivers.base import SandboxDriver
from cleankoda.shared.limits import (
    MAX_RPC_FRAME_BYTES,
    RPC_OUTER_TIMEOUT_GRACE_S,
    SANDBOX_WORKSPACE_DIR,
)
from cleankoda.shared.models import (
    IsolationLevel,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)
from cleankoda.shared.protocol import RpcRequest, RpcResponse


@runtime_checkable
class MicroVMTransport(Protocol):
    """Low-level MicroVM host transport (e.g., Firecracker vsock, E2B SDK, Modal, Fly Machines)."""

    async def boot_vm(self, sandbox_id: str, spec: SandboxSpec) -> str:
        """Boot a clean MicroVM and return its runtime handle / vsock endpoint identifier."""
        ...

    async def send_rpc_frame(
        self,
        vm_ref: str,
        request_json: str,
        timeout_s: float,
    ) -> str:
        """Send a single JSON RpcRequest frame across the VM boundary and return raw JSON."""
        ...

    async def terminate_vm(self, vm_ref: str) -> None:
        """Permanently destroy the MicroVM instance."""
        ...

    async def cleanup_orphans(self) -> int:
        """Sweep orphaned managed MicroVMs left over from prior runs."""
        ...


class MicroVMSandboxDriver(SandboxDriver):
    """SandboxDriver targeting hardware-virtualized MicroVMs over a pluggable MicroVMTransport."""

    def __init__(
        self,
        transport: MicroVMTransport,
        backend_name: str = "microvm",
    ) -> None:
        self._transport: MicroVMTransport = transport
        self._backend_name: str = backend_name

    @property
    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.MICROVM

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        sandbox_id = f"sbx-vm-{uuid4().hex[:10]}"
        vm_ref = await self._transport.boot_vm(sandbox_id, spec)
        return SandboxHandle(
            sandbox_id=sandbox_id,
            backend=self._backend_name,
            isolation_level=self.isolation_level,
            state=SandboxState.ASSIGNED,
            image_id=spec.image_id,
            network_policy=spec.network_policy,
            workspace_path=SANDBOX_WORKSPACE_DIR,
            runtime_ref=vm_ref,
            ephemeral_workspace=True,
        )

    async def execute_rpc(self, handle: SandboxHandle, request: RpcRequest) -> RpcResponse:
        if handle.state == SandboxState.DESTROYED:
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                error=f"MicroVM sandbox '{handle.sandbox_id}' has already been destroyed.",
            )

        started = time.perf_counter()
        outer_timeout = request.timeout_s + RPC_OUTER_TIMEOUT_GRACE_S
        payload = request.model_dump_json()

        try:
            raw_response = await asyncio.wait_for(
                self._transport.send_rpc_frame(handle.runtime_ref, payload, request.timeout_s),
                timeout=outer_timeout,
            )
        except asyncio.TimeoutError:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=124,
                timed_out=True,
                duration_ms=elapsed_ms,
                error=f"MicroVM RPC transport timed out after {outer_timeout:g}s.",
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                duration_ms=elapsed_ms,
                error=f"MicroVM RPC transport error: {exc}",
            )

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if len(raw_response.encode("utf-8")) > MAX_RPC_FRAME_BYTES:
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                truncated=True,
                duration_ms=elapsed_ms,
                error=f"MicroVM RPC response exceeded frame cap ({MAX_RPC_FRAME_BYTES} bytes).",
            )

        try:
            return RpcResponse.model_validate_json(raw_response.strip().splitlines()[-1])
        except Exception as exc:
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                duration_ms=elapsed_ms,
                error=f"Failed to parse MicroVM RPC response JSON: {exc}",
            )

    async def destroy(self, handle: SandboxHandle) -> None:
        if handle.state == SandboxState.DESTROYED:
            return
        await self._transport.terminate_vm(handle.runtime_ref)
        handle.state = SandboxState.DESTROYED

    async def cleanup_orphans(self) -> int:
        return await self._transport.cleanup_orphans()
