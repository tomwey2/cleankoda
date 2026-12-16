"""Isolated per-session Control Plane context eliminating global singleton coupling."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from cleankoda.config import AppConfig
from cleankoda.control_plane.policy import AuditLog, PolicyConfig, PolicyEngine
from cleankoda.control_plane.storage import ControlPlaneStorage
from cleankoda.memory import Memory, MemoryInFile
from cleankoda.prompts import SYSTEM_PROMPT
from cleankoda.sandbox import DEFAULT_IMAGE, Sandbox
from cleankoda.state import SessionState

if TYPE_CHECKING:
    from cleankoda.control_plane.sandbox_manager import SandboxLifecycleManager


@dataclass
class SessionContext:
    """Self-contained Control Plane state bundle for one local or remote coding session."""

    session_id: str
    workspace: Path
    app_config: AppConfig
    session_state: SessionState
    storage: ControlPlaneStorage
    memory: Memory
    sandbox: Sandbox
    metadata: dict[str, str] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        workspace: Path,
        *,
        app_config: AppConfig | None = None,
        session_state: SessionState | None = None,
        memory: Memory | None = None,
        sandbox: Sandbox | None = None,
        lifecycle_manager: "SandboxLifecycleManager | None" = None,
        ephemeral_workspace: bool = False,
        policy_config: PolicyConfig | None = None,
        state_root: Path | None = None,
        system_prompt: str = SYSTEM_PROMPT,
        session_id: str | None = None,
    ) -> "SessionContext":
        """Construct a fresh isolated SessionContext scoped to `workspace`."""
        resolved_ws = workspace.resolve()
        sid = session_id or f"sess-{uuid4().hex[:10]}"
        cfg = app_config or AppConfig(workspace=resolved_ws)
        state = session_state or SessionState()
        storage = ControlPlaneStorage.for_workspace(resolved_ws, state_root=state_root)

        if sandbox is None:
            audit_log = AuditLog(log_file=storage.audit_log_file)
            policy_engine = (
                lifecycle_manager.policy_engine
                if lifecycle_manager is not None
                else PolicyEngine(config=policy_config, audit_log=audit_log)
            )
            sandbox = Sandbox(
                workspace=resolved_ws,
                default_image_id=cfg.sandbox if cfg.sandbox else DEFAULT_IMAGE,
                policy_engine=policy_engine,
                lifecycle_manager=lifecycle_manager,
                ephemeral_workspace=ephemeral_workspace,
            )

        if memory is None:
            memory = MemoryInFile(file=storage.memory_file, system_prompt=system_prompt)

        return cls(
            session_id=sid,
            workspace=resolved_ws,
            app_config=cfg,
            session_state=state,
            storage=storage,
            memory=memory,
            sandbox=sandbox,
        )
