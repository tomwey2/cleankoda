"""Workspace execution environment lifecycle facade with fail-closed security semantics."""

from pathlib import Path

from cleankoda.sandbox.base_env import ExecutionEnvironment, UnavailableEnvironment
from cleankoda.sandbox.config import DEFAULT_IMAGE, SandboxImageOption
from cleankoda.sandbox.docker_env import DockerEnvironment
from cleankoda.sandbox.host_env import HostEnvironment
from cleankoda.shared.models import IsolationLevel
from cleankoda.state import clear_status, set_status


class Sandbox:
    """Manages workspace execution environment lifecycle (hardened docker / dev-only local)."""

    def __init__(
        self,
        workspace: Path,
        default_image_id: str | None = DEFAULT_IMAGE,
        allow_dev_fallback: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.workspace_path = self.workspace
        self.is_starting: bool = False
        self.allow_dev_fallback: bool = allow_dev_fallback
        self.last_error: str | None = None

        self.current_env: ExecutionEnvironment = HostEnvironment(self.workspace)
        if default_image_id and default_image_id != "host":
            self.current_env = DockerEnvironment(default_image_id, self.workspace)

    @property
    def isolation_level(self) -> IsolationLevel:
        """Return the isolation level of the active execution environment."""
        return self.current_env.isolation_level

    @property
    def is_available(self) -> bool:
        """Return True if the current execution environment is ready to execute commands."""
        return not isinstance(self.current_env, UnavailableEnvironment)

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

    def stop(self) -> None:
        """Cleanly shut down the active execution environment."""
        self.current_env.stop()
