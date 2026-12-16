"""Pluggable sandbox driver auto-selection factory with fail-closed semantics."""

import os
from typing import Any

import docker
from docker.errors import DockerException

from cleankoda.sandbox.drivers.base import SandboxDriver
from cleankoda.sandbox.drivers.docker_driver import DockerSandboxDriver
from cleankoda.sandbox.drivers.local_dev_driver import LocalProcessSandboxDriver


def _connect_docker_client(docker_client: Any | None = None) -> Any:
    """Verify Docker daemon reachability or raise RuntimeError."""
    client = docker_client if docker_client is not None else docker.from_env()
    client.ping()
    return client


def select_sandbox_driver(
    backend: str | None = None,
    *,
    docker_client: Any | None = None,
) -> SandboxDriver:
    """Select a SandboxDriver based on explicit backend or SANDBOX_BACKEND env var.

    Supported backends:
        - "docker": Fail-closed hardened Docker driver.
        - "gvisor": Fail-closed Docker driver using gVisor (`runtime="runsc"`).
        - "kata": Fail-closed Docker driver using Kata Containers (`runtime="kata-runtime"`).
        - "local_process": Dev-only local subprocess driver (`PROCESS_DEV_ONLY`).
        - "auto": Uses hardened Docker if daemon is reachable, else falls back to `local_process`.
    """
    chosen = (backend or os.getenv("SANDBOX_BACKEND") or "auto").strip().lower()

    if chosen == "local_process":
        return LocalProcessSandboxDriver()

    if chosen == "docker":
        try:
            client = _connect_docker_client(docker_client)
        except (DockerException, Exception) as exc:
            raise RuntimeError(
                f"SANDBOX_BACKEND='docker' requested, but Docker daemon is unavailable: {exc}"
            ) from exc
        return DockerSandboxDriver(docker_client=client)

    if chosen == "gvisor":
        try:
            client = _connect_docker_client(docker_client)
        except (DockerException, Exception) as exc:
            raise RuntimeError(
                f"SANDBOX_BACKEND='gvisor' requested, but Docker daemon is unavailable: {exc}"
            ) from exc
        return DockerSandboxDriver(docker_client=client, runtime="runsc")

    if chosen == "kata":
        try:
            client = _connect_docker_client(docker_client)
        except (DockerException, Exception) as exc:
            raise RuntimeError(
                f"SANDBOX_BACKEND='kata' requested, but Docker daemon is unavailable: {exc}"
            ) from exc
        return DockerSandboxDriver(docker_client=client, runtime="kata-runtime")

    if chosen == "auto":
        try:
            client = _connect_docker_client(docker_client)
            return DockerSandboxDriver(docker_client=client)
        except Exception:
            return LocalProcessSandboxDriver()

    raise ValueError(
        f"Unsupported SANDBOX_BACKEND '{chosen}'. "
        "Expected one of: auto, docker, gvisor, kata, local_process."
    )
