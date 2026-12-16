"""Unit tests for gVisor/Kata Docker runtime, MicroVMSandboxDriver, and driver selection factory."""

import asyncio
from unittest.mock import MagicMock

import pytest

from cleankoda.control_plane import SandboxLifecycleManager, SandboxManagerConfig
from cleankoda.sandbox import (
    DockerSandboxDriver,
    LocalProcessSandboxDriver,
    MicroVMSandboxDriver,
    select_sandbox_driver,
)
from cleankoda.shared import (
    IsolationLevel,
    RpcMethod,
    RpcRequest,
    RpcResponse,
    SandboxSpec,
    SandboxState,
)


class _FakeMicroVMTransport:
    """In-memory MicroVM transport stub simulating Firecracker vsock / E2B / Modal."""

    def __init__(self) -> None:
        self.booted: list[str] = []
        self.terminated: list[str] = []
        self.orphans_swept: int = 2

    async def boot_vm(self, sandbox_id: str, spec: SandboxSpec) -> str:
        vm_ref = f"vsock://cid-100/{sandbox_id}"
        self.booted.append(vm_ref)
        return vm_ref

    async def send_rpc_frame(
        self,
        vm_ref: str,
        request_json: str,
        timeout_s: float,
    ) -> str:
        req = RpcRequest.model_validate_json(request_json)
        resp = RpcResponse(
            rpc_id=req.rpc_id,
            method=req.method,
            ok=True,
            exit_code=0,
            data={"vm_ref": vm_ref, "uid": 1000, "rootfs_readonly": True},
        )
        return resp.model_dump_json()

    async def terminate_vm(self, vm_ref: str) -> None:
        self.terminated.append(vm_ref)

    async def cleanup_orphans(self) -> int:
        return self.orphans_swept


def test_docker_driver_with_gvisor_runtime_reports_gvisor_kata_isolation() -> None:
    fake_ctr = MagicMock()
    fake_ctr.id = "ctr-gvisor-1"
    mock_client = MagicMock()
    mock_client.containers.run.return_value = fake_ctr

    driver = DockerSandboxDriver(docker_client=mock_client, runtime="runsc")
    assert driver.isolation_level == IsolationLevel.GVISOR_KATA

    async def _run() -> None:
        handle = await driver.provision(SandboxSpec(image_id="cleankoda-sandbox:local"))
        assert handle.isolation_level == IsolationLevel.GVISOR_KATA
        assert handle.backend == "docker:runsc"
        run_kwargs = mock_client.containers.run.call_args.kwargs
        assert run_kwargs["runtime"] == "runsc"
        assert run_kwargs["network_mode"] == "none"

    asyncio.run(_run())


def test_microvm_driver_works_end_to_end_with_lifecycle_manager() -> None:
    transport = _FakeMicroVMTransport()
    driver = MicroVMSandboxDriver(transport=transport, backend_name="firecracker")
    assert driver.isolation_level == IsolationLevel.MICROVM

    async def _run() -> None:
        cfg = SandboxManagerConfig(
            warm_pool_size=1,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="firecracker-python:1.0"),
        )
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        orphans = await manager.start()
        assert orphans == 2
        assert len(transport.booted) == 1

        sbx = await manager.claim_sandbox(owner="microvm-test")
        assert sbx.isolation_level == IsolationLevel.MICROVM
        assert sbx.state == SandboxState.ASSIGNED

        # Allowed RPC crosses into MicroVM transport
        resp = await manager.execute_rpc(sbx.sandbox_id, RpcMethod.SYS_INSPECT)
        assert resp.ok is True
        assert resp.data["uid"] == 1000

        # Policy DENY is blocked before reaching MicroVM transport
        deny_resp = await manager.execute_rpc(
            sbx.sandbox_id,
            RpcMethod.FS_READ,
            {"path": ".env"},
        )
        assert deny_resp.ok is False
        assert deny_resp.exit_code == 126

        await manager.shutdown()
        assert len(transport.terminated) == len(transport.booted)

    asyncio.run(_run())


def test_select_sandbox_driver_modes_and_fail_closed() -> None:
    assert isinstance(select_sandbox_driver("local_process"), LocalProcessSandboxDriver)

    reachable_client = MagicMock()
    reachable_client.ping.return_value = True
    docker_drv = select_sandbox_driver("docker", docker_client=reachable_client)
    assert isinstance(docker_drv, DockerSandboxDriver)
    assert docker_drv.isolation_level == IsolationLevel.HARDENED_DOCKER

    gvisor_drv = select_sandbox_driver("gvisor", docker_client=reachable_client)
    assert isinstance(gvisor_drv, DockerSandboxDriver)
    assert gvisor_drv.isolation_level == IsolationLevel.GVISOR_KATA

    broken_client = MagicMock()
    broken_client.ping.side_effect = RuntimeError("daemon offline")

    # Explicit docker/gvisor/kata MUST fail closed
    for strict_backend in ("docker", "gvisor", "kata"):
        with pytest.raises(RuntimeError):
            select_sandbox_driver(strict_backend, docker_client=broken_client)

    # Auto falls back cleanly to LocalProcessSandboxDriver (explicitly PROCESS_DEV_ONLY)
    auto_drv = select_sandbox_driver("auto", docker_client=broken_client)
    assert isinstance(auto_drv, LocalProcessSandboxDriver)

    with pytest.raises(ValueError):
        select_sandbox_driver("unknown_backend")
