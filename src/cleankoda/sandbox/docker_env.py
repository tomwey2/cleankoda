"""Hardened Docker execution environment for isolated shell command execution."""

import asyncio
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import docker
from docker.errors import DockerException

from cleankoda.sandbox.base_env import ExecutionEnvironment
from cleankoda.shared.limits import (
    DEFAULT_PIDS_LIMIT,
    MANAGED_LABEL_KEY,
    MANAGED_LABEL_VALUE,
    MAX_OUTPUT_BYTES,
    SANDBOX_ID_LABEL_KEY,
    SANDBOX_WORKSPACE_DIR,
)
from cleankoda.shared.models import IsolationLevel, NetworkPolicy


class DockerEnvironment(ExecutionEnvironment):
    """Hardened, air-gapped Docker execution environment for workspace commands."""

    def __init__(
        self,
        image_id: str,
        workspace_path: Path,
        max_output_chars: int = 12000,
        network_policy: NetworkPolicy = NetworkPolicy.NONE,
        pids_limit: int = DEFAULT_PIDS_LIMIT,
        mem_limit: str = "2g",
        cpu_limit: float = 2.0,
    ) -> None:
        super().__init__(image_id, workspace_path, max_output_chars)
        self.client = docker.from_env()
        self.container: Any | None = None
        self.sandbox_id: str = f"sbx-{uuid4().hex[:10]}"
        self.network_policy: NetworkPolicy = network_policy
        self.pids_limit: int = pids_limit
        self.mem_limit: str = mem_limit
        self.cpu_limit: float = cpu_limit
        self._ready_event = asyncio.Event()

    @property
    def isolation_level(self) -> IsolationLevel:
        return IsolationLevel.HARDENED_DOCKER

    def _sync_start(self) -> None:
        """Start the hardened workspace container synchronously."""
        if self.container is not None:
            return

        if self.network_policy != NetworkPolicy.NONE:
            raise NotImplementedError(
                f"Network policy '{self.network_policy.value}' is not yet supported."
            )

        uid = os.getuid() if hasattr(os, "getuid") else 1000
        gid = os.getgid() if hasattr(os, "getgid") else 1000

        try:
            volumes = {
                str(self.workspace_path): {
                    "bind": SANDBOX_WORKSPACE_DIR,
                    "mode": "rw",
                }
            }

            tmpfs = {
                "/tmp": "rw,noexec,nosuid,size=64m",
            }

            environment = {
                "HOME": "/tmp",
                "CI": "true",
                "TERM": "dumb",
                "SANDBOX_WORKSPACE": SANDBOX_WORKSPACE_DIR,
            }

            labels = {
                MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
                SANDBOX_ID_LABEL_KEY: self.sandbox_id,
            }

            self.container = self.client.containers.run(
                image=self.image.id,
                command=["sleep", "infinity"],
                detach=True,
                volumes=volumes,
                tmpfs=tmpfs,
                working_dir=SANDBOX_WORKSPACE_DIR,
                user=f"{uid}:{gid}",
                network_mode="none",
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                pids_limit=self.pids_limit,
                mem_limit=self.mem_limit,
                memswap_limit=self.mem_limit,
                nano_cpus=int(self.cpu_limit * 1_000_000_000),
                environment=environment,
                labels=labels,
            )
        except DockerException as exc:
            raise RuntimeError(f"Error starting Docker sandbox: {exc}") from exc

    def start(self) -> None:
        """Start the workspace container synchronously."""
        try:
            self._sync_start()
        finally:
            self._ready_event.set()

    async def start_async(self) -> None:
        """Start the container asynchronously in a worker thread."""
        try:
            await asyncio.to_thread(self._sync_start)
        finally:
            self._ready_event.set()

    def _sync_exec(self, command: str) -> dict[str, Any]:
        """Blocking exec call via Docker SDK using argv list and bounded streaming reads."""
        if not self.container:
            return {
                "success": False,
                "exit_code": -1,
                "output": "Error: The sandbox container is not running.",
            }

        exec_instance = self.client.api.exec_create(
            self.container.id,
            cmd=["sh", "-c", command],
            workdir=SANDBOX_WORKSPACE_DIR,
            environment={"TERM": "dumb", "CI": "true", "HOME": "/tmp"},
        )

        output_stream = self.client.api.exec_start(exec_instance, stream=True)
        buf = bytearray()
        truncated_transport = False
        for chunk in output_stream:
            if not chunk:
                continue
            remaining = MAX_OUTPUT_BYTES - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated_transport = True
            else:
                truncated_transport = True

        inspect_data = self.client.api.exec_inspect(exec_instance["Id"])
        exit_code = inspect_data.get("ExitCode", 0)

        output_text = buf.decode("utf-8", errors="replace").strip()
        if truncated_transport:
            output_text += "\n\n[... Output truncated at transport byte limit ...]"
        output_text = self._truncate_output(output_text)

        return {
            "success": exit_code == 0,
            "exit_code": exit_code,
            "output": output_text or "(No output)",
        }

    async def run(self, command: str, timeout: int = 30) -> dict[str, Any]:
        """Execute a shell command asynchronously with a timeout inside the Docker sandbox."""
        if not self._ready_event.is_set():
            await self._ready_event.wait()

        if not self.container:
            await self.start_async()

        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, self._sync_exec, command),
                timeout=float(timeout),
            )
        except asyncio.TimeoutError:
            return {
                "success": False,
                "exit_code": 124,
                "output": f"Command timeout reached after {timeout} seconds.",
            }
        except Exception as exc:
            return {
                "success": False,
                "exit_code": -1,
                "output": f"Execution error: {exc}",
            }

    def stop(self) -> None:
        """Force-remove the container cleanly."""
        if self.container:
            try:
                self.container.remove(force=True)
            except Exception:
                try:
                    self.container.kill()
                except Exception:
                    pass
            self.container = None
        self._ready_event.clear()
