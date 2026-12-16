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


class BootMode(str, Enum):
    """How a claimed sandbox was provisioned."""

    WARM_POOL = "warm_pool"
    COLD_START = "cold_start"


class SandboxSummary(BaseModel):
    """Control Plane lifecycle view of a managed sandbox instance."""

    sandbox_id: str
    owner: str = ""
    backend: str
    isolation_level: IsolationLevel
    state: SandboxState
    boot_mode: BootMode | None = None
    provision_ms: float = 0.0
    image_id: str
    network_policy: NetworkPolicy = NetworkPolicy.NONE
    ephemeral_workspace: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    assigned_at: datetime | None = None
    last_activity_at: datetime | None = None
    expires_at: datetime | None = None
    destroyed_at: datetime | None = None
    destroy_reason: str | None = None
    rpc_count: int = 0


class PoolStats(BaseModel):
    """Live telemetry for the Control Plane sandbox warm pool and TTL reaper."""

    target_warm_size: int = 0
    warm_ready: int = 0
    active_assigned: int = 0
    destroyed_total: int = 0
    warm_claims: int = 0
    cold_boots: int = 0
    avg_warm_claim_ms: float = 0.0
    avg_cold_boot_ms: float = 0.0
    reaped_idle: int = 0
    reaped_expired: int = 0
    orphans_cleaned: int = 0


class HarvestedFile(BaseModel):
    """A validated workspace file harvested out of an ephemeral sandbox."""

    path: str
    content: str
    bytes: int
    sha256: str
    truncated: bool = False


class SeedReport(BaseModel):
    """Outcome of secret-filtered workspace seeding into an ephemeral sandbox."""

    seeded_files: list[str] = Field(default_factory=list)
    skipped_secrets: list[str] = Field(default_factory=list)
    skipped_ignored: list[str] = Field(default_factory=list)
    total_bytes: int = 0
    initial_hashes: dict[str, str] = Field(default_factory=dict)


class HarvestResult(BaseModel):
    """Structured diff & harvested file bundle extracted from an ephemeral sandbox."""

    added: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    files: dict[str, HarvestedFile] = Field(default_factory=dict)
    unified_diff: str = ""
    skipped_paths: list[str] = Field(default_factory=list)


class TaskStatus(str, Enum):
    """Execution status of an asynchronous Control Plane agent task."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskSnapshot(BaseModel):
    """Authoritative Control Plane state snapshot for a submitted agent task."""

    task_id: str
    status: TaskStatus = TaskStatus.QUEUED
    prompt: str
    sandbox_id: str | None = None
    sandbox_boot_mode: BootMode | None = None
    sandbox_provision_ms: float = 0.0
    sandbox_destroyed: bool = False
    model: str = ""
    isolation_level: IsolationLevel | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    output_text: str = ""
    harvested_files: dict[str, HarvestedFile] = Field(default_factory=dict)
    added_files: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    error: str | None = None
    events_count: int = 0
