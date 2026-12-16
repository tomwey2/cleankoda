"""Isolated Control Plane state storage strictly separated from sandbox workspaces."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re


def get_control_plane_state_root() -> Path:
    """Return the root directory for trusted Control Plane state (outside any workspace)."""
    custom_dir = os.getenv("CLEANKODA_STATE_DIR")
    if custom_dir and custom_dir.strip():
        return Path(custom_dir).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "cleankoda").resolve()


def _workspace_project_key(workspace: Path) -> str:
    """Derive a stable, filesystem-safe project key combining name slug and path hash."""
    resolved = workspace.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-z0-9]+", "-", resolved.name.lower()).strip("-") or "workspace"
    return f"{slug[:24]}-{digest}"


@dataclass(frozen=True)
class ControlPlaneStorage:
    """Project-scoped Control Plane paths kept strictly outside the untrusted sandbox."""

    workspace: Path
    project_dir: Path

    @classmethod
    def for_workspace(
        cls,
        workspace: Path,
        state_root: Path | None = None,
    ) -> "ControlPlaneStorage":
        """Create a ControlPlaneStorage handle scoped to `workspace`."""
        resolved_ws = workspace.resolve()
        root = state_root.resolve() if state_root is not None else get_control_plane_state_root()
        project_dir = root / "projects" / _workspace_project_key(resolved_ws)
        return cls(workspace=resolved_ws, project_dir=project_dir)

    @property
    def memory_file(self) -> Path:
        """Path to the active conversation memory JSON file."""
        return self.project_dir / "memory.json"

    @property
    def conversations_dir(self) -> Path:
        """Directory storing archived conversation JSON snapshots."""
        return self.project_dir / "conversations"

    @property
    def plans_dir(self) -> Path:
        """Directory storing generated TDD implementation plans."""
        return self.project_dir / "plans"

    @property
    def audit_log_file(self) -> Path:
        """Path to the append-only JSONL RPC audit log."""
        return self.project_dir / "audit.jsonl"

    def plan_file_for(self, safe_title: str, issue_id: str | None = None) -> Path:
        """Return the canonical Markdown plan file path for an issue or goal."""
        if issue_id:
            return self.plans_dir / f"plan_{safe_title}_{issue_id}.md"
        return self.plans_dir / f"plan_{safe_title}.md"
