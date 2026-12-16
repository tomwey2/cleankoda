"""Unit tests for DockerSandboxDriver and LocalProcessSandboxDriver."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cleankoda.sandbox.drivers import DockerSandboxDriver, LocalProcessSandboxDriver
from cleankoda.shared import (
    IsolationLevel,
    MANAGED_LABEL_KEY,
    MANAGED_LABEL_VALUE,
    NetworkPolicy,
    RpcMethod,
    RpcRequest,
    RpcResponse,
    SANDBOX_AGENT_PATH,
    SANDBOX_GID,
    SANDBOX_ID_LABEL_KEY,
    SANDBOX_UID,
    SANDBOX_WORKSPACE_DIR,
    SandboxSpec,
    SandboxState,
)


def test_local_process_driver_scrubs_secrets_and_destroys_ephemeral_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai")
    monkeypatch.setenv("CONTROL_PLANE_SECRET", "super-secret-value")
    monkeypatch.setenv("TRELLO_TOKEN", "trello-secret-token")

    driver = LocalProcessSandboxDriver()
    assert driver.isolation_level == IsolationLevel.PROCESS_DEV_ONLY

    async def _run() -> None:
        spec = SandboxSpec(image_id="host", ephemeral_workspace=True)
        handle = await driver.provision(spec)
        workspace_dir = Path(handle.workspace_path)
        assert handle.isolation_level == IsolationLevel.PROCESS_DEV_ONLY
        assert handle.state == SandboxState.ASSIGNED
        assert workspace_dir.is_dir()

        inspect_resp = await driver.execute_rpc(
            handle,
            RpcRequest(method=RpcMethod.SYS_INSPECT),
        )
        assert inspect_resp.ok is True
        env_keys = inspect_resp.data["env_keys"]
        assert "OPENAI_API_KEY" not in env_keys
        assert "CONTROL_PLANE_SECRET" not in env_keys
        assert "TRELLO_TOKEN" not in env_keys
        assert inspect_resp.data["leaked_sensitive_keys"] == []

        shell_resp = await driver.execute_rpc(
            handle,
            RpcRequest(method=RpcMethod.EXEC_SHELL, params={"command": "env"}),
        )
        assert shell_resp.ok is True
        assert "sk-secret-openai" not in shell_resp.stdout
        assert "super-secret-value" not in shell_resp.stdout
        assert "trello-secret-token" not in shell_resp.stdout

        write_resp = await driver.execute_rpc(
            handle,
            RpcRequest(
                method=RpcMethod.FS_WRITE,
                params={"path": "demo.txt", "content": "isolated"},
            ),
        )
        assert write_resp.ok is True

        read_resp = await driver.execute_rpc(
            handle,
            RpcRequest(method=RpcMethod.FS_READ, params={"path": "demo.txt"}),
        )
        assert read_resp.ok is True
        assert read_resp.data["content"] == "isolated"

        await driver.destroy(handle)
        assert handle.state == SandboxState.DESTROYED
        assert not workspace_dir.exists()

        post_destroy = await driver.execute_rpc(
            handle,
            RpcRequest(method=RpcMethod.SYS_INSPECT),
        )
        assert post_destroy.ok is False
        assert "destroyed" in (post_destroy.error or "")

    asyncio.run(_run())


def test_docker_driver_enforces_hardened_container_flags_and_orphan_cleanup() -> None:
    fake_container = MagicMock()
    fake_container.id = "ctr-hardened-123"

    orphan_a = MagicMock()
    orphan_b = MagicMock()

    mock_client = MagicMock()
    mock_client.containers.run.return_value = fake_container
    mock_client.containers.get.return_value = fake_container
    mock_client.containers.list.return_value = [orphan_a, orphan_b]

    driver = DockerSandboxDriver(docker_client=mock_client)
    assert driver.isolation_level == IsolationLevel.HARDENED_DOCKER

    async def _run() -> None:
        spec = SandboxSpec(
            image_id="cleankoda-sandbox:local",
            network_policy=NetworkPolicy.NONE,
            memory_limit="256m",
            cpu_limit=0.5,
            pids_limit=64,
            read_only_rootfs=True,
            ephemeral_workspace=True,
        )
        handle = await driver.provision(spec)
        assert handle.runtime_ref == "ctr-hardened-123"
        assert handle.isolation_level == IsolationLevel.HARDENED_DOCKER
        assert handle.network_policy == NetworkPolicy.NONE

        run_kwargs = mock_client.containers.run.call_args.kwargs
        assert run_kwargs["network_mode"] == "none"
        assert "dns" not in run_kwargs
        assert run_kwargs["read_only"] is True
        assert run_kwargs["cap_drop"] == ["ALL"]
        assert run_kwargs["security_opt"] == ["no-new-privileges:true"]
        assert run_kwargs["pids_limit"] == 64
        assert run_kwargs["mem_limit"] == "256m"
        assert run_kwargs["memswap_limit"] == "256m"
        assert run_kwargs["nano_cpus"] == 500_000_000
        assert run_kwargs["user"] == f"{SANDBOX_UID}:{SANDBOX_GID}"
        assert run_kwargs["working_dir"] == SANDBOX_WORKSPACE_DIR
        assert run_kwargs["volumes"] == {}
        assert "/tmp" in run_kwargs["tmpfs"]
        assert SANDBOX_WORKSPACE_DIR in run_kwargs["tmpfs"]
        assert run_kwargs["labels"][MANAGED_LABEL_KEY] == MANAGED_LABEL_VALUE
        assert run_kwargs["labels"][SANDBOX_ID_LABEL_KEY] == handle.sandbox_id

        # Zero secret keys in container environment
        env = run_kwargs["environment"]
        assert all("KEY" not in k and "SECRET" not in k and "TOKEN" not in k for k in env)

        # Verify execute_rpc calls `docker exec -i <container> python3 -u /opt/sandbox/rpc_agent.py`
        expected_resp = RpcResponse(
            rpc_id="rpc-check",
            method=RpcMethod.SYS_INSPECT,
            ok=True,
            data={"uid": 1000, "rootfs_readonly": True},
        )
        fake_proc = MagicMock()
        with (
            patch(
                "cleankoda.sandbox.drivers.docker_driver.asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=fake_proc,
            ) as mock_exec,
            patch(
                "cleankoda.sandbox.drivers.docker_driver.exchange_rpc_over_stdio",
                new_callable=AsyncMock,
                return_value=expected_resp,
            ),
        ):
            req = RpcRequest(rpc_id="rpc-check", method=RpcMethod.SYS_INSPECT)
            resp = await driver.execute_rpc(handle, req)
            assert resp.ok is True
            assert resp.data["rootfs_readonly"] is True
            exec_args = mock_exec.call_args.args
            assert exec_args == (
                "docker",
                "exec",
                "-i",
                "ctr-hardened-123",
                "python3",
                "-u",
                SANDBOX_AGENT_PATH,
            )

        await driver.destroy(handle)
        assert handle.state == SandboxState.DESTROYED
        fake_container.remove.assert_called_once_with(force=True)

        removed_count = await driver.cleanup_orphans()
        assert removed_count == 2
        mock_client.containers.list.assert_called_once_with(
            all=True,
            filters={"label": f"{MANAGED_LABEL_KEY}={MANAGED_LABEL_VALUE}"},
        )
        orphan_a.remove.assert_called_once_with(force=True)
        orphan_b.remove.assert_called_once_with(force=True)

    asyncio.run(_run())


def test_docker_driver_rejects_unconfigured_allowlist_proxy_fail_closed() -> None:
    mock_client = MagicMock()
    driver = DockerSandboxDriver(docker_client=mock_client)
    spec = SandboxSpec(
        image_id="cleankoda-sandbox:local",
        network_policy=NetworkPolicy.ALLOWLIST_PROXY,
    )

    with pytest.raises(NotImplementedError):
        asyncio.run(driver.provision(spec))
