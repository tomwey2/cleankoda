"""Sandbox image catalog and configuration helpers."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxImageOption:
    """Metadata describing a selectable sandbox runtime image."""

    id: str
    name: str
    description: str


DEFAULT_IMAGE = "host"
DEFAULT_HARDENED_IMAGE = "cleankoda-sandbox:local"

AVAILABLE_IMAGES: list[SandboxImageOption] = [
    # --- Hardened Local Build ---
    SandboxImageOption(
        id=DEFAULT_HARDENED_IMAGE,
        name="Hardened Python Sandbox (local)",
        description="Air-gapped non-root image with immutable /opt/sandbox/rpc_agent.py",
    ),
    # --- Python ---
    SandboxImageOption(
        id="ghcr.io/astral-sh/uv:python3.11-bookworm-slim",
        name="Python 3.11 + uv",
        description="Astral uv, pip, Python 3.11 (Debian Bookworm)",
    ),
    SandboxImageOption(
        id="ghcr.io/astral-sh/uv:python3.12-bookworm-slim",
        name="Python 3.12 + uv",
        description="Astral uv, pip, Python 3.12 (Debian Bookworm)",
    ),
    # --- Java / Spring Boot ---
    SandboxImageOption(
        id="maven:3.9-eclipse-temurin-21",
        name="Java 21 + Maven",
        description="Eclipse Temurin JDK 21 & Maven 3.9 (Spring Boot 3)",
    ),
    SandboxImageOption(
        id="maven:3.9-eclipse-temurin-17",
        name="Java 17 + Maven",
        description="Eclipse Temurin JDK 17 & Maven 3.9 (Spring Boot LTS)",
    ),
    SandboxImageOption(
        id="gradle:jdk21",
        name="Java 21 + Gradle",
        description="Official Gradle image with JDK 21",
    ),
    # --- Node.js / React / Frontend ---
    SandboxImageOption(
        id="node:22-bookworm-slim",
        name="Node.js 22 LTS",
        description="Node 22, npm, npx, yarn (Vite, React, Next.js)",
    ),
    SandboxImageOption(
        id="node:20-bookworm-slim",
        name="Node.js 20 LTS",
        description="Node 20, npm, npx, yarn (Frontend environment)",
    ),
    # --- System / Dev-Only Local Process ---
    SandboxImageOption(
        id="ubuntu:24.04",
        name="Ubuntu 24.04",
        description="General-purpose Linux base environment",
    ),
    SandboxImageOption(
        id="host",
        name="Host (Dev-Only, No Container)",
        description="Execute commands as local subprocesses (dev-only, scrubbed env)",
    ),
]

AVAILABLE_IMAGES_BY_ID: dict[str, SandboxImageOption] = {
    img.id: img for img in AVAILABLE_IMAGES
}


def get_sandbox_image(image_id: str | None) -> SandboxImageOption:
    """Return the SandboxImageOption corresponding to the given image ID."""
    if not image_id or image_id == "host":
        return AVAILABLE_IMAGES_BY_ID["host"]
    if image_id in AVAILABLE_IMAGES_BY_ID:
        return AVAILABLE_IMAGES_BY_ID[image_id]
    return SandboxImageOption(
        id=image_id,
        name=image_id,
        description=f"Docker image ({image_id})",
    )


# Backward-compatible alias for legacy callers (to be removed in Phase 2).
get_standbox_image = get_sandbox_image
