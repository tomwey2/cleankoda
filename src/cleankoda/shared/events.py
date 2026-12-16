"""Typed agent and sandbox lifecycle events with SSE serialization support."""

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class AgentEventType(str, Enum):
    """Canonical event types emitted by the Control Plane orchestrator."""

    TASK_STARTED = "task.started"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    TASK_CANCELLED = "task.cancelled"
    AGENT_LIFECYCLE = "agent.lifecycle"
    AGENT_THOUGHT = "agent.thought"
    TOOL_CALL_STARTED = "tool.started"
    TOOL_CALL_COMPLETED = "tool.completed"
    POLICY_DENIED = "policy.denied"
    SANDBOX_CLAIMED = "sandbox.claimed"
    SANDBOX_DESTROYED = "sandbox.destroyed"
    ARTIFACT_HARVESTED = "artifact.harvested"


class AgentEvent(BaseModel):
    """Structured event emitted across Control Plane streams (TUI, Headless, and Resumable SSE)."""

    seq: int = 0
    task_id: str = ""
    event_type: AgentEventType
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    data: dict[str, Any] = Field(default_factory=dict)

    def to_sse(self) -> str:
        """Format this event as a standard Server-Sent Events (SSE) frame."""
        payload = self.model_dump_json()
        return f"id: {self.seq}\nevent: {self.event_type.value}\ndata: {payload}\n\n"
