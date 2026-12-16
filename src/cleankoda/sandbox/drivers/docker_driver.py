"""Hardened Docker-per-session sandbox driver enforcing air-gapped, non-root isolation."""

import asyncio
from typing import Any
from uuid import uuid4

import docker
from docker.errors import DockerException, NotFound

from cleankoda.sandbox.drivers.base import SandboxDriver, exchange_rpc_over_stdio
from cleankoda.shared.limits import (
    MANAGED_LABEL_KEY,
    MANAGED_LABEL_VALUE,
    MAX_FILE_BYTES,
    MAX_OUTPUT_BYTES,
    RPC_OUTER_TIMEOUT_GRACE_S,
    SANDBOX_AGENT_PATH,
    SANDBOX_GID,
    SANDBOX_ID_LABEL_KEY,
    SANDBOX_UID,
    SANDBOX_WORKSPACE_DIR,
)
from cleankoda.shared.models import (
    IsolationLevel,
    NetworkPolicy,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)
from cleankoda.shared.protocol import RpcRequest, RpcResponse


class DockerSandboxDriver(SandboxDriver):
    """Runs one hardened ephemeral Docker container per session and drives it via `docker exec -i`."""

    def __init__(
        self,
        docker_client: Any | None = None,
        docker_binary: str = "docker",
        runtime: str | None = None,
    ) -> None:
        self._client: Any | None = docker_client
        self._docker_binary: str = docker_binary
        self._runtime: str | None = runtime

    @property
    def isolation_level(self) -> IsolationLevel:
        if self._runtime:
            return IsolationLevel.GVISOR_KATA
        return IsolationLevel.HARDENED_DOCKER

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                self._client = docker.from_env()
            except DockerException as exc:
                raise RuntimeError(f"Docker daemon is not available: {exc}") from exc
        return self._client

    def _build_run_kwargs(self, sandbox_id: str, spec: SandboxSpec) -> dict[str, Any]:
        """Construct hardened Docker container creation kwargs with zero Control Plane secrets."""
        if spec.network_policy == NetworkPolicy.NONE:
            network_mode = "none"
        else:
            raise NotImplementedError(
                f"Network policy '{spec.network_policy.value}' is not yet configured. "
                "Use NetworkPolicy.NONE or configure an L7 allowlist egress proxy."
            )

        tmpfs: dict[str, str] = {
            "/tmp": f"rw,noexec,nosuid,size={spec.tmp_tmpfs_mb}m",
        }
        volumes: dict[str, dict[str, str]] = {}

        if spec.ephemeral_workspace:
            tmpfs[SANDBOX_WORKSPACE_DIR] = (
                f"rw,nosuid,size={spec.workspace_tmpfs_mb}m,"
                f"uid={SANDBOX_UID},gid={SANDBOX_GID}"
            )
        elif spec.host_workspace_path is not None:
            volumes[str(spec.host_workspace_path.resolve())] = {
                "bind": SANDBOX_WORKSPACE_DIR,
                "mode": "rw",
            }
        else:
            raise ValueError(
                "host_workspace_path must be provided when ephemeral_workspace is False."
            )

        environment: dict[str, str] = {
            "HOME": "/tmp",
            "CI": "true",
            "TERM": "dumb",
            "PYTHONUNBUFFERED": "1",
            "SANDBOX_WORKSPACE": SANDBOX_WORKSPACE_DIR,
            "SANDBOX_MAX_OUTPUT_BYTES": str(MAX_OUTPUT_BYTES),
            "SANDBOX_MAX_FILE_BYTES": str(MAX_FILE_BYTES),
        }

        labels: dict[str, str] = {
            MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
            SANDBOX_ID_LABEL_KEY: sandbox_id,
        }

        run_kwargs: dict[str, Any] = {
            "image": spec.image_id,
            "command": ["sleep", "infinity"],
            "detach": True,
            "name": f"cleankoda-{sandbox_id}",
            "network_mode": network_mode,
            "read_only": spec.read_only_rootfs,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "pids_limit": spec.pids_limit,
            "mem_limit": spec.memory_limit,
            "memswap_limit": spec.memory_limit,
            "nano_cpus": int(spec.cpu_limit * 1_000_000_000),
            "user": f"{SANDBOX_UID}:{SANDBOX_GID}",
            "working_dir": SANDBOX_WORKSPACE_DIR,
            "tmpfs": tmpfs,
            "volumes": volumes,
            "environment": environment,
            "labels": labels,
        }
        if self._runtime:
            run_kwargs["runtime"] = self._runtime
        return run_kwargs

    def _provision_sync(self, sandbox_id: str, spec: SandboxSpec) -> str:
        client = self._get_client()
        run_kwargs = self._build_run_kwargs(sandbox_id, spec)
        try:
            container = client.containers.run(**run_kwargs)
            return str(container.id)
        except DockerException as exc:
            raise RuntimeError(f"Failed to start hardened Docker sandbox: {exc}") from exc

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        sandbox_id = f"sbx-{uuid4().hex[:10]}"
        container_id = await asyncio.to_thread(self._provision_sync, sandbox_id, spec)
        backend_name = f"docker:{self._runtime}" if self._runtime else "docker"
        return SandboxHandle(
            sandbox_id=sandbox_id,
            backend=backend_name,
            isolation_level=self.isolation_level,
            state=SandboxState.ASSIGNED,
            image_id=spec.image_id,
            network_policy=spec.network_policy,
            workspace_path=SANDBOX_WORKSPACE_DIR,
            runtime_ref=container_id,
            ephemeral_workspace=spec.ephemeral_workspace,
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

        proc = await asyncio.create_subprocess_exec(
            self._docker_binary,
            "exec",
            "-i",
            handle.runtime_ref,
            "python3",
            "-u",
            SANDBOX_AGENT_PATH,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        outer_timeout = request.timeout_s + RPC_OUTER_TIMEOUT_GRACE_S
        return await exchange_rpc_over_stdio(
            proc=proc,
            request=request,
            outer_timeout_s=outer_timeout,
            kill_group_on_timeout=False,
        )

    def _destroy_sync(self, container_id: str) -> None:
        client = self._get_client()
        try:
            container = client.containers.get(container_id)
            container.remove(force=True)
        except NotFound:
            return
        except DockerException:
            return

    async def destroy(self, handle: SandboxHandle) -> None:
        if handle.state == SandboxState.DESTROYED:
            return
        await asyncio.to_thread(self._destroy_sync, handle.runtime_ref)
        handle.state = SandboxState.DESTROYED

    def _cleanup_orphans_sync(self) -> int:
        client = self._get_client()
        removed = 0
        try:
            containers = client.containers.list(
                all=True,
                filters={"label": f"{MANAGED_LABEL_KEY}={MANAGED_LABEL_VALUE}"},
            )
        except DockerException:
            return 0

        for container in containers:
            try:
                container.remove(force=True)
                removed += 1
            except DockerException:
                continue
        return removed

    async def cleanup_orphans(self) -> int:
        return await asyncio.to_thread(self._cleanup_orphans_sync)
