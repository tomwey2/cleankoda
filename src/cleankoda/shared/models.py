"""Shared sandbox domain models across Control Plane, Driver Boundary, and Clients."""

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field

from cleankoda.shared.limits import (
    DEFAULT_CPU_LIMIT,
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_PIDS_LIMIT,
    DEFAULT_TMP_TMPFS_MB,
    DEFAULT_WORKSPACE_TMPFS_MB,
    SANDBOX_WORKSPACE_DIR,
)
from cleankoda.shared.protocol import RpcMethod


class AuditDecision(str, Enum):
    """Policy engine evaluation outcome for an RPC call."""

    ALLOW = "ALLOW"
    DENY = "DENY"


class AuditEntry(BaseModel):
    """Immutable audit record capturing a Control Plane policy & execution outcome."""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sandbox_id: str
    rpc_id: str
    method: RpcMethod
    decision: AuditDecision
    reason: str = ""
    duration_ms: float = 0.0
    exit_code: int | None = None
    truncated: bool = False
    timed_out: bool = False


class IsolationLevel(str, Enum):
    """Strength of the execution isolation boundary."""

    MICROVM = "microvm"
    GVISOR_KATA = "gvisor_kata"
    HARDENED_DOCKER = "hardened_docker"
    PROCESS_DEV_ONLY = "process_dev_only"


class NetworkPolicy(str, Enum):
    """Outbound network policy enforced on a sandbox."""

    NONE = "none"
    ALLOWLIST_PROXY = "allowlist_proxy"


class SandboxState(str, Enum):
    """Lifecycle state of an ephemeral sandbox instance."""

    PROVISIONING = "provisioning"
    WARM_IDLE = "warm_idle"
    ASSIGNED = "assigned"
    DESTROYED = "destroyed"


class SandboxSpec(BaseModel):
    """Declarative specification for provisioning a sandbox instance."""

    image_id: str
    network_policy: NetworkPolicy = NetworkPolicy.NONE
    memory_limit: str = DEFAULT_MEMORY_LIMIT
    cpu_limit: float = Field(default=DEFAULT_CPU_LIMIT, gt=0.0)
    pids_limit: int = Field(default=DEFAULT_PIDS_LIMIT, ge=16)
    read_only_rootfs: bool = True
    ephemeral_workspace: bool = True
    workspace_tmpfs_mb: int = Field(default=DEFAULT_WORKSPACE_TMPFS_MB, ge=16)
    tmp_tmpfs_mb: int = Field(default=DEFAULT_TMP_TMPFS_MB, ge=16)
    host_workspace_path: Path | None = None


class SandboxHandle(BaseModel):
    """Transport-agnostic descriptor for a provisioned sandbox."""

    sandbox_id: str
    backend: str
    isolation_level: IsolationLevel
    state: SandboxState = SandboxState.ASSIGNED
    image_id: str
    network_policy: NetworkPolicy = NetworkPolicy.NONE
    workspace_path: str = SANDBOX_WORKSPACE_DIR
    runtime_ref: str
    ephemeral_workspace: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
