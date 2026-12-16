"""Abstract execution environment base class and fail-closed sentinel environment."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from cleankoda.sandbox.config import SandboxImageOption, get_sandbox_image
from cleankoda.shared.models import IsolationLevel


class ExecutionEnvironment(ABC):
    """Abstract base class for execution environments (host & sandbox)."""

    def __init__(
        self,
        image_id: str,
        workspace_path: Path,
        max_output_chars: int = 12000,
    ) -> None:
        self.image: SandboxImageOption = get_sandbox_image(image_id)
        self.workspace_path = workspace_path.resolve()
        self.max_output_chars = max_output_chars

    @property
    def isolation_level(self) -> IsolationLevel:
        """Return the isolation level enforced by this environment."""
        return IsolationLevel.PROCESS_DEV_ONLY

    def _truncate_output(self, text: str) -> str:
        """Shorten excessively long output to protect the LLM context window."""
        if len(text) > self.max_output_chars:
            omitted = len(text) - self.max_output_chars
            return (
                text[: self.max_output_chars]
                + f"\n\n[... {omitted} Zeichen gekürzt / Output Truncated ...]"
            )
        return text

    @abstractmethod
    async def run(self, command: str, timeout: int = 30) -> dict[str, Any]:
        """Execute a shell command and return {success, exit_code, output}."""

    def start(self) -> None:
        """Optional hook for starting resources (e.g., Docker containers)."""

    def stop(self) -> None:
        """Optional hook for releasing resources."""


class UnavailableEnvironment(ExecutionEnvironment):
    """Fail-closed environment that refuses execution when a sandbox failed to start."""

    def __init__(
        self,
        workspace_path: Path,
        reason: str,
        image_id: str = "unavailable",
    ) -> None:
        super().__init__(image_id, workspace_path)
        self.reason = reason

    async def run(self, command: str, timeout: int = 30) -> dict[str, Any]:
        """Refuse command execution instead of silently running on the host."""
        return {
            "success": False,
            "exit_code": 126,
            "output": (
                f"Error: Sandbox is unavailable ({self.reason}). "
                "Fail-closed: refusing to execute commands on the host."
            ),
        }
