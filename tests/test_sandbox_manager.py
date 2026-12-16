"""Unit and integration tests for SandboxLifecycleManager (Warm Pool, Never-Recycle, TTL Reaper)."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.control_plane import SandboxLifecycleManager, SandboxManagerConfig
from cleankoda.memory import Memory
from cleankoda.sandbox import LocalProcessSandboxDriver, Sandbox
from cleankoda.shared import (
    BootMode,
    IsolationLevel,
    RpcMethod,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)


def test_warm_pool_claim_replenish_and_never_recycle() -> None:
    async def _run() -> None:
        driver = LocalProcessSandboxDriver()
        cfg = SandboxManagerConfig(
            warm_pool_size=2,
            idle_ttl_s=300.0,
            max_ttl_s=600.0,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        )
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        try:
            await manager.start()
            stats = manager.get_pool_stats()
            assert stats.warm_ready == 2
            assert stats.active_assigned == 0

            # Claim Sandbox A from warm pool
            sbx_a = await manager.claim_sandbox(owner="tenant-a")
            assert sbx_a.boot_mode == BootMode.WARM_POOL
            assert sbx_a.state == SandboxState.ASSIGNED

            # Write a file into Sandbox A (taints it)
            write_resp = await manager.execute_rpc(
                sbx_a.sandbox_id,
                RpcMethod.FS_WRITE,
                {"path": "secret_tenant_a.txt", "content": "tenant-a-data"},
            )
            assert write_resp.ok is True

            # Wait briefly for async warm-pool replenishment to top pool back up to 2
            for _ in range(30):
                if manager.get_pool_stats().warm_ready == 2:
                    break
                await asyncio.sleep(0.02)
            assert manager.get_pool_stats().warm_ready == 2

            # Permanently destroy tainted Sandbox A (NEVER recycled)
            destroyed = await manager.destroy_sandbox(sbx_a.sandbox_id, reason="session_done")
            assert destroyed is not None
            assert destroyed.state == SandboxState.DESTROYED
            assert destroyed.destroy_reason == "session_done"

            # Subsequent RPC to destroyed Sandbox A must be rejected
            stale_resp = await manager.execute_rpc(
                sbx_a.sandbox_id,
                RpcMethod.FS_LIST,
                {"path": "."},
            )
            assert stale_resp.ok is False

            # Claim Sandbox B -> must be completely clean with zero Tenant A files
            sbx_b = await manager.claim_sandbox(owner="tenant-b")
            assert sbx_b.sandbox_id != sbx_a.sandbox_id
            assert sbx_b.boot_mode == BootMode.WARM_POOL

            list_resp = await manager.execute_rpc(
                sbx_b.sandbox_id,
                RpcMethod.FS_LIST,
                {"path": "."},
            )
            assert list_resp.ok is True
            assert list_resp.data["entries"] == []
        finally:
            await manager.shutdown()

        final_stats = manager.get_pool_stats()
        assert final_stats.warm_ready == 0
        assert final_stats.active_assigned == 0
        assert final_stats.warm_claims == 2

    asyncio.run(_run())


def test_ttl_and_idle_reaper_destroys_expired_sandboxes() -> None:
    async def _run() -> None:
        driver = LocalProcessSandboxDriver()
        cfg = SandboxManagerConfig(
            warm_pool_size=0,
            idle_ttl_s=60.0,
            max_ttl_s=300.0,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        )
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        try:
            await manager.start()
            sbx_idle = await manager.claim_sandbox(owner="idle-user")
            sbx_max = await manager.claim_sandbox(owner="max-user")
            assert sbx_idle.boot_mode == BootMode.COLD_START

            base_now = datetime.now(timezone.utc)
            # Keep sbx_max active near check time, leave sbx_idle untouched for 90s
            reaped_1 = await manager.reap_expired(now=base_now + timedelta(seconds=30))
            assert reaped_1 == 0

            # Advance 90s -> both would exceed idle_ttl (60s), so refresh sbx_max first
            await manager.execute_rpc(sbx_max.sandbox_id, RpcMethod.SYS_INSPECT)
            # Manually place sbx_idle's last_activity_at 90s in the past
            manager._assigned[sbx_idle.sandbox_id].summary.last_activity_at = (
                base_now - timedelta(seconds=90)
            )
            reaped_idle = await manager.reap_expired(now=base_now)
            assert reaped_idle == 1
            idle_record = manager.get_sandbox(sbx_idle.sandbox_id)
            assert idle_record is not None
            assert idle_record.destroy_reason == "idle_ttl_expired"

            # Advance past max_ttl (300s) -> sbx_max reaped by max_ttl_expired
            reaped_max = await manager.reap_expired(now=base_now + timedelta(seconds=400))
            assert reaped_max == 1
            max_record = manager.get_sandbox(sbx_max.sandbox_id)
            assert max_record is not None
            assert max_record.destroy_reason == "max_ttl_expired"

            stats = manager.get_pool_stats()
            assert stats.reaped_idle == 1
            assert stats.reaped_expired == 1
            assert stats.active_assigned == 0
        finally:
            await manager.shutdown()

    asyncio.run(_run())


def test_orphan_cleanup_on_start_and_full_drain_on_shutdown() -> None:
    async def _run() -> None:
        counter = 0

        async def _fake_provision(spec: SandboxSpec) -> SandboxHandle:
            nonlocal counter
            counter += 1
            return SandboxHandle(
                sandbox_id=f"sbx-mock-{counter}",
                backend="mock",
                isolation_level=IsolationLevel.HARDENED_DOCKER,
                image_id=spec.image_id,
                runtime_ref=f"ctr-{counter}",
            )

        driver = MagicMock()
        driver.isolation_level = IsolationLevel.HARDENED_DOCKER
        driver.cleanup_orphans = AsyncMock(return_value=3)
        driver.provision = AsyncMock(side_effect=_fake_provision)
        driver.destroy = AsyncMock()

        cfg = SandboxManagerConfig(warm_pool_size=2, reaper_interval_s=60.0)
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        orphans = await manager.start()
        assert orphans == 3
        assert manager.get_pool_stats().orphans_cleaned == 3
        assert manager.get_pool_stats().warm_ready == 2

        claimed = await manager.claim_sandbox(owner="worker-1")
        assert claimed.boot_mode == BootMode.WARM_POOL

        await manager.shutdown()
        assert manager.get_pool_stats().warm_ready == 0
        assert manager.get_pool_stats().active_assigned == 0
        assert driver.destroy.await_count >= 2

    asyncio.run(_run())


def test_sandbox_pool_command_and_clear_rotates_tainted_sandbox(tmp_path: Path) -> None:
    async def _run() -> None:
        driver = LocalProcessSandboxDriver()
        cfg = SandboxManagerConfig(
            warm_pool_size=1,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        )
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        try:
            await manager.start()
            sandbox = Sandbox(
                workspace=tmp_path,
                default_image_id="host",
                lifecycle_manager=manager,
                ephemeral_workspace=True,
            )
            agent = Agent(memory=Memory(system_prompt="Test"), tools=[], sandbox=sandbox)
            ctx = CommandContext(memory=agent.memory, agent=agent)

            # Trigger lazy claim via RPC
            resp = await sandbox.execute_rpc(RpcMethod.SYS_INSPECT)
            assert resp.ok is True
            first_id = sandbox._managed_sandbox_id
            assert first_id is not None

            pool_res = await registry.dispatch_async("/sandbox pool", ctx)
            assert pool_res.output is not None
            assert "Sandbox Warm Pool & Lifecycle Telemetry" in pool_res.output
            assert "Active Assigned : 1" in pool_res.output

            # /clear must permanently destroy the tainted sandbox (Never-Recycle)
            clear_res = await registry.dispatch_async("/clear", ctx)
            assert clear_res.output is not None
            assert "Conversation memory cleared." in clear_res.output
            assert sandbox._managed_sandbox_id is None
            first_summary = manager.get_sandbox(first_id)
            assert first_summary is not None
            assert first_summary.state == SandboxState.DESTROYED
            assert first_summary.destroy_reason == "conversation_cleared"
        finally:
            await manager.shutdown()

    asyncio.run(_run())
