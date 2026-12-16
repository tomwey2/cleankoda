"""Workspace execution environment lifecycle facade with policy-gated RPC boundary."""

from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from cleankoda.control_plane.policy import AuditLog, PolicyEngine, PolicyViolationError
from cleankoda.sandbox.base_env import ExecutionEnvironment, UnavailableEnvironment
from cleankoda.sandbox.config import DEFAULT_IMAGE, SandboxImageOption
from cleankoda.sandbox.docker_env import DockerEnvironment
from cleankoda.sandbox.drivers.base import SandboxDriver
from cleankoda.sandbox.drivers.docker_driver import DockerSandboxDriver
from cleankoda.sandbox.drivers.local_dev_driver import LocalProcessSandboxDriver
from cleankoda.sandbox.host_env import HostEnvironment
from cleankoda.shared.limits import DEFAULT_RPC_TIMEOUT_S, SANDBOX_WORKSPACE_DIR
from cleankoda.shared.models import (
    IsolationLevel,
    NetworkPolicy,
    PoolStats,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)
from cleankoda.shared.protocol import RpcMethod, RpcRequest, RpcResponse
from cleankoda.state import clear_status, set_status

if TYPE_CHECKING:
    from cleankoda.control_plane.sandbox_manager import SandboxLifecycleManager


class Sandbox:
    """Manages workspace execution environment lifecycle and policy-gated RPC execution."""

    def __init__(
        self,
        workspace: Path,
        default_image_id: str | None = DEFAULT_IMAGE,
        allow_dev_fallback: bool = False,
        policy_engine: PolicyEngine | None = None,
        audit_log: AuditLog | None = None,
        driver: SandboxDriver | None = None,
        lifecycle_manager: "SandboxLifecycleManager | None" = None,
        ephemeral_workspace: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.workspace_path = self.workspace
        self.is_starting: bool = False
        self.allow_dev_fallback: bool = allow_dev_fallback
        self.ephemeral_workspace: bool = ephemeral_workspace
        self.last_error: str | None = None
        self.lifecycle_manager: "SandboxLifecycleManager | None" = lifecycle_manager
        self.policy_engine: PolicyEngine = (
            lifecycle_manager.policy_engine
            if lifecycle_manager is not None
            else (policy_engine or PolicyEngine(audit_log=audit_log))
        )
        self._custom_driver: SandboxDriver | None = driver
        self._driver: SandboxDriver | None = driver
        self._active_handle: SandboxHandle | None = None
        self._managed_sandbox_id: str | None = None
        self._session_sandbox_id: str = f"sbx-{uuid4().hex[:10]}"

        self.current_env: ExecutionEnvironment = HostEnvironment(self.workspace)
        if default_image_id and default_image_id != "host":
            self.current_env = DockerEnvironment(default_image_id, self.workspace)

    @property
    def audit_log(self) -> AuditLog:
        """Return the Control Plane audit log attached to this sandbox's PolicyEngine."""
        return self.policy_engine.audit_log

    @property
    def isolation_level(self) -> IsolationLevel:
        """Return the isolation level of the active execution environment."""
        if self.lifecycle_manager is not None:
            return self.lifecycle_manager.driver.isolation_level
        if self._custom_driver is not None:
            return self._custom_driver.isolation_level
        return self.current_env.isolation_level

    @property
    def is_available(self) -> bool:
        """Return True if the current execution environment is ready to execute commands."""
        return not isinstance(self.current_env, UnavailableEnvironment)

    @property
    def active_handle(self) -> SandboxHandle | None:
        """Return the active SandboxHandle if one has been provisioned."""
        return self._active_handle

    async def _ensure_driver_and_handle(self) -> tuple[SandboxDriver, SandboxHandle]:
        """Ensure an active SandboxDriver and SandboxHandle exist for the current environment."""
        if self._custom_driver is not None:
            if (
                self._active_handle is None
                or self._active_handle.state == SandboxState.DESTROYED
            ):
                spec = SandboxSpec(
                    image_id=self.get_sandbox_image().id,
                    network_policy=NetworkPolicy.NONE,
                    ephemeral_workspace=False,
                    host_workspace_path=self.workspace,
                )
                self._active_handle = await self._custom_driver.provision(spec)
            return self._custom_driver, self._active_handle

        if isinstance(self.current_env, DockerEnvironment):
            if self.current_env.container is None:
                await self.current_env.start_async()
            container_id = str(self.current_env.container.id)
            if (
                not isinstance(self._driver, DockerSandboxDriver)
                or self._active_handle is None
                or self._active_handle.runtime_ref != container_id
                or self._active_handle.state == SandboxState.DESTROYED
            ):
                self._driver = DockerSandboxDriver(docker_client=self.current_env.client)
                self._active_handle = SandboxHandle(
                    sandbox_id=self.current_env.sandbox_id,
                    backend="docker",
                    isolation_level=IsolationLevel.HARDENED_DOCKER,
                    state=SandboxState.ASSIGNED,
                    image_id=self.current_env.image.id,
                    network_policy=self.current_env.network_policy,
                    workspace_path=SANDBOX_WORKSPACE_DIR,
                    runtime_ref=container_id,
                    ephemeral_workspace=False,
                )
            return self._driver, self._active_handle

        if (
            not isinstance(self._driver, LocalProcessSandboxDriver)
            or self._active_handle is None
            or self._active_handle.state == SandboxState.DESTROYED
            or self._active_handle.workspace_path != str(self.workspace)
        ):
            self._driver = LocalProcessSandboxDriver()
            spec = SandboxSpec(
                image_id="host",
                network_policy=NetworkPolicy.NONE,
                ephemeral_workspace=False,
                host_workspace_path=self.workspace,
            )
            self._active_handle = await self._driver.provision(spec)
        return self._driver, self._active_handle

    async def execute_rpc(
        self,
        method: RpcMethod,
        params: dict[str, Any] | None = None,
        timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
    ) -> RpcResponse:
        """Evaluate Control Plane policy, dispatch typed RPC into the sandbox, and audit outcome."""
        if self.lifecycle_manager is not None:
            if self._managed_sandbox_id is None:
                spec = SandboxSpec(
                    image_id=self.get_sandbox_image().id,
                    network_policy=NetworkPolicy.NONE,
                    ephemeral_workspace=self.ephemeral_workspace,
                    host_workspace_path=None if self.ephemeral_workspace else self.workspace,
                )
                summary = await self.lifecycle_manager.claim_sandbox(
                    owner="cli-session",
                    spec=spec,
                )
                self._managed_sandbox_id = summary.sandbox_id
            return await self.lifecycle_manager.execute_rpc(
                self._managed_sandbox_id,
                method,
                params=params,
                timeout_s=timeout_s,
            )

        request = RpcRequest(
            method=method,
            params=params or {},
            timeout_s=timeout_s,
        )

        if not self.is_available:
            reason = (
                f"Sandbox is unavailable ({getattr(self.current_env, 'reason', 'unknown')}). "
                f"Fail-closed: refusing RPC '{method.value}'."
            )
            self.policy_engine.record_denial(self._session_sandbox_id, request, reason)
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=126,
                error=reason,
            )

        try:
            self.policy_engine.evaluate(self._session_sandbox_id, request)
        except PolicyViolationError as exc:
            return RpcResponse(
                rpc_id=request.rpc_id,
                method=request.method,
                ok=False,
                exit_code=126,
                stderr=exc.reason,
                error=exc.reason,
            )

        driver, handle = await self._ensure_driver_and_handle()
        response = await driver.execute_rpc(handle, request)
        self.policy_engine.record_result(self._session_sandbox_id, request, response)
        return response

    async def start_async(self) -> None:
        """Start the configured execution environment if it is a Docker environment."""
        image_id = self.get_sandbox_image().id
        if image_id and image_id not in ("host", "unavailable"):
            await self.switch_environment(image_id)

    async def switch_environment(self, image_id: str | None) -> str:
        """Stop the active environment and asynchronously switch to a container or dev-only host.

        Fail-closed by default: when starting a Docker sandbox fails and `allow_dev_fallback`
        is False, execution is blocked via `UnavailableEnvironment` rather than silently
        downgrading to host execution.
        """
        self.current_env.stop()
        self._active_handle = None
        self._session_sandbox_id = f"sbx-{uuid4().hex[:10]}"
        if self._custom_driver is None:
            self._driver = None
        self.last_error = None

        if image_id and image_id != "host":
            self.is_starting = True
            set_status("sandbox", f"Sandbox: starting ({image_id})...")
            try:
                new_env = DockerEnvironment(image_id, self.workspace)
                await new_env.start_async()
                self.current_env = new_env
                return f"Sandbox enabled: Image [{image_id}]"
            except Exception as exc:
                self.last_error = str(exc)
                if self.allow_dev_fallback:
                    self.current_env = HostEnvironment(self.workspace)
                    return (
                        f"Warning: Error starting sandbox ({exc}). "
                        "Explicit dev fallback active: running in PROCESS_DEV_ONLY mode."
                    )
                self.current_env = UnavailableEnvironment(
                    workspace_path=self.workspace,
                    reason=str(exc),
                )
                return (
                    f"Error starting sandbox ({exc}). "
                    "Fail-closed: host fallback is disabled. "
                    "Use '/sandbox off' to explicitly enable dev-only local execution."
                )
            finally:
                self.is_starting = False
                clear_status("sandbox")
        else:
            self.is_starting = False
            clear_status("sandbox")
            self.current_env = HostEnvironment(self.workspace)
            return "Sandbox disabled: Commands run directly on the host (PROCESS_DEV_ONLY)."

    async def switch_runner(
        self, use_sandbox_param: bool, image_id: str | None = None
    ) -> str:
        """Safely switch execution environment in sandbox."""
        if use_sandbox_param and image_id and image_id != "host":
            return await self.switch_environment(image_id)
        return await self.switch_environment("host")

    def get_sandbox_image(self) -> SandboxImageOption:
        """Return the SandboxImageOption of the active environment."""
        return self.current_env.image

    async def toggle_sandbox(self, enabled: bool) -> str:
        """Toggle sandbox execution environment on or off."""
        if enabled:
            image_id = self.get_sandbox_image().id
            return await self.switch_runner(True, image_id)
        return await self.switch_runner(False)

    async def reset_session(self, reason: str = "session_reset") -> None:
        """Destroy any tainted ephemeral sandbox so the next session gets a fresh instance."""
        if self.lifecycle_manager is not None and self._managed_sandbox_id is not None:
            sandbox_id = self._managed_sandbox_id
            self._managed_sandbox_id = None
            await self.lifecycle_manager.destroy_sandbox(sandbox_id, reason=reason)
        elif (
            self._driver is not None
            and self._active_handle is not None
            and self._active_handle.ephemeral_workspace
        ):
            handle = self._active_handle
            self._active_handle = None
            await self._driver.destroy(handle)
        else:
            self._active_handle = None
        self._session_sandbox_id = f"sbx-{uuid4().hex[:10]}"

    def get_pool_stats(self) -> PoolStats:
        """Return warm-pool and reaper telemetry from the lifecycle manager (or local summary)."""
        if self.lifecycle_manager is not None:
            return self.lifecycle_manager.get_pool_stats()
        active_count = 1 if self._active_handle is not None else 0
        return PoolStats(
            target_warm_size=0,
            warm_ready=0,
            active_assigned=active_count,
        )

    def stop(self) -> None:
        """Cleanly shut down the active execution environment."""
        self.current_env.stop()
        self._active_handle = None
        self._managed_sandbox_id = None
        self._session_sandbox_id = f"sbx-{uuid4().hex[:10]}"
        if self._custom_driver is None:
            self._driver = None
