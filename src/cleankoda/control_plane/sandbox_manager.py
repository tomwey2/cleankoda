"""Control Plane Sandbox Lifecycle Manager with Warm Pool, TTL Reaper, and Never-Recycle."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
import time
from typing import Any

from pydantic import BaseModel, Field

from cleankoda.control_plane.policy import PolicyEngine, PolicyViolationError
from cleankoda.sandbox.drivers.base import SandboxDriver
from cleankoda.shared.limits import (
    DEFAULT_IDLE_TTL_S,
    DEFAULT_MAX_TTL_S,
    DEFAULT_REAPER_INTERVAL_S,
    DEFAULT_RPC_TIMEOUT_S,
    DEFAULT_WARM_POOL_SIZE,
)
from cleankoda.shared.models import (
    BootMode,
    PoolStats,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
    SandboxSummary,
)
from cleankoda.shared.protocol import RpcMethod, RpcRequest, RpcResponse


def get_configured_warm_pool_size(default: int = DEFAULT_WARM_POOL_SIZE) -> int:
    """Resolve warm pool size from CLEANKODA_WARM_POOL_SIZE env var if configured."""
    raw = os.getenv("CLEANKODA_WARM_POOL_SIZE")
    if raw is None or not raw.strip():
        return default
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return default


class SandboxManagerConfig(BaseModel):
    """Configuration for warm pooling, TTL reaping, and default sandbox specs."""

    warm_pool_size: int = Field(default=DEFAULT_WARM_POOL_SIZE, ge=0)
    idle_ttl_s: float = Field(default=DEFAULT_IDLE_TTL_S, gt=0.0)
    max_ttl_s: float = Field(default=DEFAULT_MAX_TTL_S, gt=0.0)
    reaper_interval_s: float = Field(default=DEFAULT_REAPER_INTERVAL_S, gt=0.0)
    default_spec: SandboxSpec = Field(
        default_factory=lambda: SandboxSpec(image_id="cleankoda-sandbox:local")
    )
    history_size: int = Field(default=100, ge=1)


@dataclass
class _ManagedSandbox:
    """Internal tracking entry pairing a SandboxHandle with its lock and lifecycle metadata."""

    handle: SandboxHandle
    spec: SandboxSpec
    summary: SandboxSummary
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _specs_compatible(warm_spec: SandboxSpec, requested_spec: SandboxSpec) -> bool:
    """Return True if a pre-warmed sandbox satisfies the requested SandboxSpec."""
    return (
        warm_spec.image_id == requested_spec.image_id
        and warm_spec.network_policy == requested_spec.network_policy
        and warm_spec.ephemeral_workspace == requested_spec.ephemeral_workspace
        and warm_spec.read_only_rootfs == requested_spec.read_only_rootfs
        and warm_spec.host_workspace_path == requested_spec.host_workspace_path
    )


class SandboxLifecycleManager:
    """Manages warm pool pre-booting, single-session claiming, RPC proxying, and TTL reaping."""

    def __init__(
        self,
        driver: SandboxDriver,
        policy_engine: PolicyEngine | None = None,
        config: SandboxManagerConfig | None = None,
    ) -> None:
        self.driver: SandboxDriver = driver
        self.policy_engine: PolicyEngine = policy_engine or PolicyEngine()
        self.config: SandboxManagerConfig = config or SandboxManagerConfig()

        self._pool_lock = asyncio.Lock()
        self._replenish_lock = asyncio.Lock()
        self._warm_pool: deque[_ManagedSandbox] = deque()
        self._assigned: dict[str, _ManagedSandbox] = {}
        self._destroyed_history: deque[SandboxSummary] = deque(
            maxlen=self.config.history_size
        )

        self._reaper_task: asyncio.Task[None] | None = None
        self._replenish_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False

        self._warm_claims: int = 0
        self._cold_boots: int = 0
        self._warm_claim_ms_total: float = 0.0
        self._cold_boot_ms_total: float = 0.0
        self._destroyed_total: int = 0
        self._reaped_idle: int = 0
        self._reaped_expired: int = 0
        self._orphans_cleaned: int = 0

    async def start(self) -> int:
        """Sweep orphaned containers, seed the initial warm pool, and start the TTL reaper."""
        self._shutting_down = False
        self._orphans_cleaned = await self.driver.cleanup_orphans()

        if self.config.warm_pool_size > 0:
            await self.replenish_warm_pool()

        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

        return self._orphans_cleaned

    async def _provision_warm_one(self) -> _ManagedSandbox:
        """Provision one clean, unassigned sandbox for the warm pool."""
        spec = self.config.default_spec.model_copy(deep=True)
        started = time.perf_counter()
        handle = await self.driver.provision(spec)
        provision_ms = round((time.perf_counter() - started) * 1000.0, 2)
        handle.state = SandboxState.WARM_IDLE

        summary = SandboxSummary(
            sandbox_id=handle.sandbox_id,
            owner="warm_pool",
            backend=handle.backend,
            isolation_level=handle.isolation_level,
            state=SandboxState.WARM_IDLE,
            provision_ms=provision_ms,
            image_id=handle.image_id,
            network_policy=handle.network_policy,
            ephemeral_workspace=handle.ephemeral_workspace,
            created_at=handle.created_at,
        )
        return _ManagedSandbox(handle=handle, spec=spec, summary=summary)

    async def replenish_warm_pool(self) -> int:
        """Fill the warm pool up to `config.warm_pool_size` clean sandboxes."""
        created = 0
        async with self._replenish_lock:
            while not self._shutting_down:
                async with self._pool_lock:
                    deficit = self.config.warm_pool_size - len(self._warm_pool)
                if deficit <= 0:
                    break

                try:
                    record = await self._provision_warm_one()
                except Exception:
                    break

                if self._shutting_down:
                    await self.driver.destroy(record.handle)
                    break

                async with self._pool_lock:
                    if len(self._warm_pool) < self.config.warm_pool_size:
                        self._warm_pool.append(record)
                        created += 1
                    else:
                        await self.driver.destroy(record.handle)
        return created

    def _schedule_replenish(self) -> None:
        """Schedule asynchronous warm-pool replenishment without blocking the caller."""
        if self._shutting_down or self.config.warm_pool_size <= 0:
            return
        if self._replenish_task is None or self._replenish_task.done():
            self._replenish_task = asyncio.create_task(self._run_replenish_safe())

    async def _run_replenish_safe(self) -> None:
        try:
            await self.replenish_warm_pool()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def claim_sandbox(
        self,
        owner: str = "session",
        spec: SandboxSpec | None = None,
    ) -> SandboxSummary:
        """Claim a clean sandbox from the warm pool (or cold-start if pool is empty)."""
        target_spec = spec or self.config.default_spec
        started = time.perf_counter()
        claimed: _ManagedSandbox | None = None

        async with self._pool_lock:
            for idx, candidate in enumerate(self._warm_pool):
                if _specs_compatible(candidate.spec, target_spec):
                    del self._warm_pool[idx]
                    claimed = candidate
                    break

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=self.config.max_ttl_s)

        if claimed is not None:
            claim_ms = round((time.perf_counter() - started) * 1000.0, 2)
            claimed.handle.state = SandboxState.ASSIGNED
            claimed.summary.state = SandboxState.ASSIGNED
            claimed.summary.owner = owner
            claimed.summary.boot_mode = BootMode.WARM_POOL
            claimed.summary.provision_ms = claim_ms
            claimed.summary.assigned_at = now
            claimed.summary.last_activity_at = now
            claimed.summary.expires_at = expires_at

            async with self._pool_lock:
                self._assigned[claimed.handle.sandbox_id] = claimed
                self._warm_claims += 1
                self._warm_claim_ms_total += claim_ms

            self._schedule_replenish()
            return claimed.summary.model_copy(deep=True)

        # Cold-start fallback
        handle = await self.driver.provision(target_spec)
        cold_ms = round((time.perf_counter() - started) * 1000.0, 2)
        handle.state = SandboxState.ASSIGNED

        summary = SandboxSummary(
            sandbox_id=handle.sandbox_id,
            owner=owner,
            backend=handle.backend,
            isolation_level=handle.isolation_level,
            state=SandboxState.ASSIGNED,
            boot_mode=BootMode.COLD_START,
            provision_ms=cold_ms,
            image_id=handle.image_id,
            network_policy=handle.network_policy,
            ephemeral_workspace=handle.ephemeral_workspace,
            created_at=handle.created_at,
            assigned_at=now,
            last_activity_at=now,
            expires_at=expires_at,
        )
        record = _ManagedSandbox(
            handle=handle,
            spec=target_spec.model_copy(deep=True),
            summary=summary,
        )

        async with self._pool_lock:
            self._assigned[handle.sandbox_id] = record
            self._cold_boots += 1
            self._cold_boot_ms_total += cold_ms

        return summary.model_copy(deep=True)

    async def execute_rpc(
        self,
        sandbox_id: str,
        method: RpcMethod,
        params: dict[str, Any] | None = None,
        timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
    ) -> RpcResponse:
        """Evaluate Control Plane policy and execute a serialized RPC inside an assigned sandbox."""
        request = RpcRequest(
            method=method,
            params=params or {},
            timeout_s=timeout_s,
        )

        async with self._pool_lock:
            record = self._assigned.get(sandbox_id)

        if record is None or record.handle.state != SandboxState.ASSIGNED:
            reason = f"Sandbox '{sandbox_id}' is not assigned or has already been destroyed."
            self.policy_engine.record_denial(sandbox_id, request, reason)
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=1,
                error=reason,
            )

        async with record.lock:
            if record.handle.state != SandboxState.ASSIGNED:
                reason = f"Sandbox '{sandbox_id}' was destroyed before RPC dispatch."
                self.policy_engine.record_denial(sandbox_id, request, reason)
                return RpcResponse(
                    rpc_id=request.rpc_id,
                    method=request.method,
                    ok=False,
                    exit_code=1,
                    error=reason,
                )

            try:
                self.policy_engine.evaluate(sandbox_id, request)
            except PolicyViolationError as exc:
                return RpcResponse(
                    rpc_id=request.rpc_id,
                    method=request.method,
                    ok=False,
                    exit_code=126,
                    stderr=exc.reason,
                    error=exc.reason,
                )

            response = await self.driver.execute_rpc(record.handle, request)
            record.summary.last_activity_at = datetime.now(timezone.utc)
            record.summary.rpc_count += 1
            self.policy_engine.record_result(sandbox_id, request, response)
            return response

    async def destroy_sandbox(
        self,
        sandbox_id: str,
        reason: str = "manual_destroy",
    ) -> SandboxSummary | None:
        """Permanently destroy an assigned sandbox (never recycled back into the warm pool)."""
        async with self._pool_lock:
            record = self._assigned.pop(sandbox_id, None)

        if record is None:
            return None

        async with record.lock:
            await self.driver.destroy(record.handle)
            record.handle.state = SandboxState.DESTROYED
            record.summary.state = SandboxState.DESTROYED
            record.summary.destroyed_at = datetime.now(timezone.utc)
            record.summary.destroy_reason = reason

        async with self._pool_lock:
            self._destroyed_total += 1
            self._destroyed_history.append(record.summary.model_copy(deep=True))

        return record.summary.model_copy(deep=True)

    async def reap_expired(self, now: datetime | None = None) -> int:
        """Destroy any assigned sandboxes exceeding their max TTL or idle TTL."""
        check_now = now or datetime.now(timezone.utc)
        to_reap: list[tuple[str, str]] = []

        async with self._pool_lock:
            for sandbox_id, record in self._assigned.items():
                summary = record.summary
                if summary.expires_at is not None and check_now >= summary.expires_at:
                    to_reap.append((sandbox_id, "max_ttl_expired"))
                elif summary.last_activity_at is not None:
                    idle_s = (check_now - summary.last_activity_at).total_seconds()
                    if idle_s >= self.config.idle_ttl_s:
                        to_reap.append((sandbox_id, "idle_ttl_expired"))

        reaped = 0
        for sandbox_id, reason in to_reap:
            destroyed = await self.destroy_sandbox(sandbox_id, reason=reason)
            if destroyed is not None:
                reaped += 1
                if reason == "max_ttl_expired":
                    self._reaped_expired += 1
                elif reason == "idle_ttl_expired":
                    self._reaped_idle += 1
        return reaped

    async def _reaper_loop(self) -> None:
        """Background periodic TTL & idle reaper loop."""
        try:
            while not self._shutting_down:
                await asyncio.sleep(self.config.reaper_interval_s)
                if self._shutting_down:
                    break
                await self.reap_expired()
        except asyncio.CancelledError:
            return

    async def shutdown(self) -> None:
        """Cancel background tasks and destroy all warm-pool and assigned sandboxes."""
        self._shutting_down = True

        for task in (self._reaper_task, self._replenish_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._reaper_task = None
        self._replenish_task = None

        async with self._pool_lock:
            warm_records = list(self._warm_pool)
            self._warm_pool.clear()
            assigned_ids = list(self._assigned.keys())

        for record in warm_records:
            await self.driver.destroy(record.handle)
            record.handle.state = SandboxState.DESTROYED
            record.summary.state = SandboxState.DESTROYED
            record.summary.destroyed_at = datetime.now(timezone.utc)
            record.summary.destroy_reason = "shutdown"
            self._destroyed_total += 1
            self._destroyed_history.append(record.summary.model_copy(deep=True))

        for sandbox_id in assigned_ids:
            await self.destroy_sandbox(sandbox_id, reason="shutdown")

    def get_sandbox(self, sandbox_id: str) -> SandboxSummary | None:
        """Return a snapshot of a managed sandbox by ID (assigned, warm, or destroyed)."""
        record = self._assigned.get(sandbox_id)
        if record is not None:
            return record.summary.model_copy(deep=True)
        for warm_rec in self._warm_pool:
            if warm_rec.handle.sandbox_id == sandbox_id:
                return warm_rec.summary.model_copy(deep=True)
        for entry in reversed(self._destroyed_history):
            if entry.sandbox_id == sandbox_id:
                return entry.model_copy(deep=True)
        return None

    def list_sandboxes(self, include_destroyed: bool = False) -> list[SandboxSummary]:
        """Return snapshots of all managed sandboxes."""
        items: list[SandboxSummary] = [
            rec.summary.model_copy(deep=True) for rec in self._assigned.values()
        ]
        items.extend(rec.summary.model_copy(deep=True) for rec in self._warm_pool)
        if include_destroyed:
            items.extend(entry.model_copy(deep=True) for entry in self._destroyed_history)
        return items

    def get_pool_stats(self) -> PoolStats:
        """Return live telemetry for warm pool readiness, claims, and reaper counts."""
        avg_warm = (
            round(self._warm_claim_ms_total / self._warm_claims, 2)
            if self._warm_claims > 0
            else 0.0
        )
        avg_cold = (
            round(self._cold_boot_ms_total / self._cold_boots, 2)
            if self._cold_boots > 0
            else 0.0
        )
        return PoolStats(
            target_warm_size=self.config.warm_pool_size,
            warm_ready=len(self._warm_pool),
            active_assigned=len(self._assigned),
            destroyed_total=self._destroyed_total,
            warm_claims=self._warm_claims,
            cold_boots=self._cold_boots,
            avg_warm_claim_ms=avg_warm,
            avg_cold_boot_ms=avg_cold,
            reaped_idle=self._reaped_idle,
            reaped_expired=self._reaped_expired,
            orphans_cleaned=self._orphans_cleaned,
        )
