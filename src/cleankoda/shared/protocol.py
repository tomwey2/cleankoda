"""Typed JSON-RPC request and response schemas for the Control Plane <-> Sandbox boundary."""

from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from cleankoda.shared.limits import (
    DEFAULT_RPC_TIMEOUT_S,
    MAX_RPC_TIMEOUT_S,
    MIN_RPC_TIMEOUT_S,
)


class RpcMethod(str, Enum):
    """Supported narrow RPC methods crossing into the untrusted sandbox."""

    FS_READ = "fs.read"
    FS_WRITE = "fs.write"
    FS_LIST = "fs.list"
    FS_GLOB = "fs.glob"
    EXEC_SHELL = "exec.shell"
    SYS_INSPECT = "sys.inspect"


class RpcRequest(BaseModel):
    """Typed RPC invocation sent from Control Plane to the in-sandbox RPC agent."""

    rpc_id: str = Field(default_factory=lambda: f"rpc-{uuid4().hex[:12]}")
    method: RpcMethod
    params: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float = Field(
        default=DEFAULT_RPC_TIMEOUT_S,
        ge=MIN_RPC_TIMEOUT_S,
        le=MAX_RPC_TIMEOUT_S,
    )


class RpcResponse(BaseModel):
    """Typed RPC response returned from the in-sandbox RPC agent."""

    rpc_id: str
    method: RpcMethod
    ok: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False
    timed_out: bool = False
    duration_ms: float = 0.0
    error: str | None = None
