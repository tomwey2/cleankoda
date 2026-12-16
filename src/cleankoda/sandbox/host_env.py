"""Dev-only local host execution environment with scrubbed env and process-group kills."""

import asyncio
import os
from pathlib import Path
import signal
from typing import Any

from cleankoda.sandbox.base_env import ExecutionEnvironment
from cleankoda.shared.limits import MAX_OUTPUT_BYTES, SAFE_LOCAL_ENV_ALLOWLIST
from cleankoda.shared.models import IsolationLevel


def _scrubbed_host_env(workspace_path: Path) -> dict[str, str]:
    """Return a scrubbed environment containing zero Control Plane secrets."""
    env: dict[str, str] = {}
    for key in SAFE_LOCAL_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.setdefault("TERM", "dumb")
    env["CI"] = "true"
    env["HOME"] = str(workspace_path)
    return env


class HostEnvironment(ExecutionEnvironment):
    """Dev-only local subprocess runner (explicitly PROCESS_DEV_ONLY, scrubbed environment)."""

    def __init__(
        self,
        workspace_path: Path,
        max_output_chars: int = 12000,
    ) -> None:
        super().__init__("host", workspace_path, max_output_chars)

    @property
    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.PROCESS_DEV_ONLY

    async def run(self, command: str, timeout: int = 30) -> dict[str, Any]:
        """Execute a command asynchronously as a scrubbed subprocess in its own process group."""
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_shell(
                command,
                cwd=str(self.workspace_path),
                env=_scrubbed_host_env(self.workspace_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                executable="/bin/bash" if os.name != "nt" else None,
                start_new_session=True,
            )

            stdout_bytes, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=float(timeout),
            )
            exit_code = process.returncode or 0
            if len(stdout_bytes) > MAX_OUTPUT_BYTES:
                stdout_bytes = stdout_bytes[:MAX_OUTPUT_BYTES]
            output_text = stdout_bytes.decode("utf-8", errors="replace").strip()
            output_text = self._truncate_output(output_text)

            return {
                "success": exit_code == 0,
                "exit_code": exit_code,
                "output": output_text or "(No output)",
            }

        except asyncio.TimeoutError:
            if process is not None and process.pid is not None:
                if hasattr(os, "killpg"):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                else:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            return {
                "success": False,
                "exit_code": 124,
                "output": f"Command timeout reached after {timeout} seconds.",
            }
        except Exception as exc:
            return {
                "success": False,
                "exit_code": -1,
                "output": f"Host execution error: {exc}",
            }
