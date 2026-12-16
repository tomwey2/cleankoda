"""Abstract sandbox driver interface and bounded stdio RPC transport helpers."""

from abc import ABC, abstractmethod
import asyncio
import os
import signal
import time

from cleankoda.shared.limits import MAX_RPC_FRAME_BYTES
from cleankoda.shared.models import IsolationLevel, SandboxHandle, SandboxSpec
from cleankoda.shared.protocol import RpcRequest, RpcResponse


async def _read_pipe_bounded(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, bool]:
    """Read from an async stream up to max_bytes, draining excess without buffering it."""
    if stream is None:
        return b"", False

    buf = bytearray()
    exceeded = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
            if len(chunk) > remaining:
                exceeded = True
        else:
            exceeded = True
    return bytes(buf), exceeded


def terminate_process(proc: asyncio.subprocess.Process, kill_group: bool = False) -> None:
    """Force-terminate a subprocess (and optionally its entire POSIX process group)."""
    if proc.returncode is not None:
        return
    if kill_group and proc.pid is not None and hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def exchange_rpc_over_stdio(
    proc: asyncio.subprocess.Process,
    request: RpcRequest,
    outer_timeout_s: float,
    kill_group_on_timeout: bool = False,
) -> RpcResponse:
    """Send a JSON RpcRequest to a process's stdin and read a bounded RpcResponse from stdout."""
    started = time.perf_counter()
    payload = (request.model_dump_json() + "\n").encode("utf-8")

    async def _do_exchange() -> tuple[bytes, bool, bytes, int]:
        if proc.stdin is not None:
            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        stdout_task = asyncio.create_task(_read_pipe_bounded(proc.stdout, MAX_RPC_FRAME_BYTES))
        stderr_task = asyncio.create_task(_read_pipe_bounded(proc.stderr, 16_384))
        (stdout_bytes, stdout_exceeded), (stderr_bytes, _) = await asyncio.gather(
            stdout_task, stderr_task
        )
        rc = await proc.wait()
        return stdout_bytes, stdout_exceeded, stderr_bytes, rc

    try:
        stdout_bytes, stdout_exceeded, stderr_bytes, rc = await asyncio.wait_for(
            _do_exchange(),
            timeout=outer_timeout_s,
        )
    except asyncio.TimeoutError:
        terminate_process(proc, kill_group=kill_group_on_timeout)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return RpcResponse(
            rpc_id=request.rpc_id,
            method=request.method,
            ok=False,
            exit_code=124,
            timed_out=True,
            duration_ms=elapsed_ms,
            error=f"RPC transport timed out after {outer_timeout_s:g}s.",
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    if stdout_exceeded:
        return RpcResponse(
            rpc_id=request.rpc_id,
            method=request.method,
            ok=False,
            exit_code=1,
            truncated=True,
            duration_ms=elapsed_ms,
            error=f"RPC response frame exceeded transport limit ({MAX_RPC_FRAME_BYTES} bytes).",
        )

    raw_stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
    if not raw_stdout:
        err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        return RpcResponse(
            rpc_id=request.rpc_id,
            method=request.method,
            ok=False,
            exit_code=rc if rc != 0 else 1,
            stderr=err_text,
            duration_ms=elapsed_ms,
            error=err_text or f"Empty RPC response from sandbox agent (exit code {rc}).",
        )

    # Take the last non-empty JSON line in case runtime emitted warnings prior to response.
    last_line = raw_stdout.splitlines()[-1]
    try:
        return RpcResponse.model_validate_json(last_line)
    except Exception as exc:
        err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        return RpcResponse(
            rpc_id=request.rpc_id,
            method=request.method,
            ok=False,
            exit_code=rc if rc != 0 else 1,
            stderr=err_text,
            duration_ms=elapsed_ms,
            error=f"Failed to parse RPC response JSON: {exc}",
        )


class SandboxDriver(ABC):
    """Pluggable isolation runtime adapter (Docker, MicroVM, gVisor/Kata, or local dev)."""

    @property
    @abstractmethod
    def isolation_level(self) -> IsolationLevel:
        """Return the security isolation level guaranteed by this driver."""

    @abstractmethod
    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        """Provision a fresh, clean sandbox matching the provided specification."""

    @abstractmethod
    async def execute_rpc(self, handle: SandboxHandle, request: RpcRequest) -> RpcResponse:
        """Execute a typed JSON-RPC request inside the given sandbox."""

    @abstractmethod
    async def destroy(self, handle: SandboxHandle) -> None:
        """Permanently destroy the sandbox (never recycle tainted sandboxes)."""

    @abstractmethod
    async def cleanup_orphans(self) -> int:
        """Sweep orphaned managed sandboxes left behind by prior runs."""
