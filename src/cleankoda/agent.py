"""Agent orchestration module for cleankoda.

Provides the `Agent` class and `AgentLifecycle` enum which orchestrate the ReAct
(Reasoning + Acting + Observation) loop, emitting structured `AgentEvent` streams
for TUI, Headless CLI, and resumable SSE Control Plane consumers.
"""

import asyncio
from collections.abc import AsyncGenerator
from enum import Enum, auto
import time
from typing import Any

from litellm import stream_chunk_builder

from cleankoda.config import AppConfig, config
from cleankoda.control_plane.event_hub import TaskEventHub
from cleankoda.control_plane.policy import AuditLog
from cleankoda.llm import LLMService
from cleankoda.memory import Memory
from cleankoda.prompts import SYSTEM_PROMPT
from cleankoda.sandbox import Sandbox
from cleankoda.shared.events import AgentEvent, AgentEventType
from cleankoda.shared.models import AuditDecision
from cleankoda.state import SessionState, get_session_state
from cleankoda.tools import Tool, ToolRegistry


class AgentLifecycle(Enum):
    """Lifecycle states of the AI agent."""

    IDLE = auto()
    """Agent is idle and waiting for user input."""

    THINKING = auto()
    """Agent is requesting LLM completion or streaming reasoning chunks."""

    EXECUTING = auto()
    """Agent is currently executing a tool call."""

    AWAITING_CONFIRMATION = auto()
    """Agent is awaiting user confirmation before proceeding with tool execution."""

    ERROR = auto()
    """Agent encountered an error state."""


class Agent:
    """Central agent orchestrator managing the ReAct execution loop."""

    def __init__(
        self,
        memory: Memory,
        tools: list[Tool],
        sandbox: Sandbox,
        base_system_prompt: str | None = None,
        session_state: SessionState | None = None,
        app_config: AppConfig | None = None,
        llm_service: LLMService | None = None,
    ) -> None:
        """Initialize the Agent orchestrator.

        Args:
            memory: Memory instance maintaining conversation history.
            tools: List of available Tool instances.
            sandbox: Sandbox environment for command and tool execution.
            base_system_prompt: Optional base system prompt override; defaults to SYSTEM_PROMPT.
            session_state: Optional isolated per-session SessionState (defaults to local singleton).
            app_config: Optional per-session AppConfig (defaults to global config).
            llm_service: Optional LLMService override.
        """
        self.memory: Memory = memory
        self.sandbox = sandbox
        self._app_config: AppConfig | None = app_config
        self._session_state: SessionState | None = session_state
        self.llm_service: LLMService = llm_service or LLMService(
            app_config=app_config,
            session_state=session_state,
        )
        self.tool_registry = ToolRegistry(tools)
        self.state = AgentLifecycle.IDLE
        self.base_system_prompt: str = base_system_prompt or SYSTEM_PROMPT

    @property
    def session_state(self) -> SessionState:
        """Return the SessionState bound to this agent."""
        return self._session_state if self._session_state is not None else get_session_state()

    @property
    def app_config(self) -> AppConfig:
        """Return the AppConfig bound to this agent."""
        return self._app_config if self._app_config is not None else config

    async def run_events(
        self,
        cancel_event: asyncio.Event | None = None,
        max_tool_iterations: int = 25,
        task_id: str = "",
        event_hub: TaskEventHub | None = None,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Run the main agent ReAct loop and yield structured `AgentEvent` objects."""
        local_seq = 0

        def _emit(event_type: AgentEventType, data: dict[str, Any] | None = None) -> AgentEvent:
            nonlocal local_seq
            if event_hub is not None:
                return event_hub.publish(event_type, data)
            local_seq += 1
            return AgentEvent(
                seq=local_seq,
                task_id=task_id,
                event_type=event_type,
                data=data or {},
            )

        active = self.session_state.active_issue
        if active:
            dynamic_system_prompt = f"{self.base_system_prompt}{active.to_system_prompt_snippet()}"
        else:
            dynamic_system_prompt = self.base_system_prompt
        self.memory.set_system_prompt(dynamic_system_prompt)

        iteration = 0
        cancelled = False

        yield _emit(
            AgentEventType.TASK_STARTED,
            {
                "model": self.app_config.litellm_model_identifier,
                "max_tool_iterations": max_tool_iterations,
            },
        )

        try:
            # The ReAct Loop: Reasoning + Acting + Observation
            while iteration < max_tool_iterations:
                self._set_state(AgentLifecycle.THINKING)
                yield _emit(
                    AgentEventType.AGENT_LIFECYCLE,
                    {"state": AgentLifecycle.THINKING.name, "iteration": iteration + 1},
                )

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    yield _emit(
                        AgentEventType.TASK_CANCELLED,
                        {"message": "Agent execution cancelled."},
                    )
                    break

                iteration += 1
                chunks: list[Any] = []
                request_messages = self.llm_service.sanitize_messages(self.memory.get_messages())

                schemas = self.tool_registry.get_schemas()
                async for chunk in self.llm_service.stream_completion(
                    messages=request_messages,
                    tools=schemas,
                    cancel_event=cancel_event,
                    chunks_out=chunks,
                ):
                    yield _emit(
                        AgentEventType.AGENT_THOUGHT,
                        {"delta": chunk, "iteration": iteration},
                    )

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    yield _emit(
                        AgentEventType.TASK_CANCELLED,
                        {"message": "Agent execution cancelled."},
                    )
                    break

                if not chunks:
                    break

                stream_response_obj = stream_chunk_builder(chunks, messages=request_messages)
                if stream_response_obj is None:
                    break

                usage_record = self.llm_service.extract_usage_and_cost(
                    stream_response_obj,
                    model=self.app_config.litellm_model_identifier,
                )
                usage_dict = usage_record.to_dict() if usage_record is not None else None

                choices = getattr(stream_response_obj, "choices", None)
                if not choices:
                    break

                response_msg = getattr(choices[0], "message", None)
                if response_msg is None:
                    break

                tool_calls = getattr(response_msg, "tool_calls", None)
                if not tool_calls:
                    content_text = getattr(response_msg, "content", None)
                    if content_text:
                        last_msg = self.memory.messages[-1] if self.memory.messages else None
                        last_role = (
                            last_msg.get("role")
                            if isinstance(last_msg, dict)
                            else getattr(last_msg, "role", None)
                        )
                        if last_role != "assistant":
                            self.memory.add_assistant(content_text, usage=usage_dict)
                    break

                if hasattr(response_msg, "model_dump"):
                    response_msg_dict = response_msg.model_dump(exclude_none=True)
                elif hasattr(response_msg, "dict"):
                    response_msg_dict = response_msg.dict(exclude_none=True)
                elif isinstance(response_msg, dict):
                    response_msg_dict = response_msg
                else:
                    response_msg_dict = {"role": "assistant"}

                if isinstance(response_msg_dict, dict):
                    response_msg_dict["role"] = "assistant"
                    if usage_dict is not None:
                        response_msg_dict["usage"] = usage_dict

                self.memory.add_message(response_msg_dict)

                cancelled_in_tools = False
                for tool_call in tool_calls:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled_in_tools = True
                        cancelled = True
                        yield _emit(
                            AgentEventType.TASK_CANCELLED,
                            {"message": "Tool execution cancelled."},
                        )
                        break

                    func = getattr(tool_call, "function", None)
                    func_name = getattr(func, "name", "unknown") if func else "unknown"
                    func_args = getattr(func, "arguments", "") if func else ""
                    tool_call_id = getattr(tool_call, "id", "") or f"call_{func_name}"

                    display_str = self.llm_service.format_tool_call_display(func_name, func_args)
                    yield _emit(
                        AgentEventType.TOOL_CALL_STARTED,
                        {
                            "tool_name": func_name,
                            "arguments": func_args,
                            "tool_call_id": tool_call_id,
                            "display": display_str,
                        },
                    )

                    raw_audit = getattr(self.sandbox, "audit_log", None)
                    audit_log = raw_audit if isinstance(raw_audit, AuditLog) else None
                    deny_before = audit_log.summary()["deny"] if audit_log is not None else 0
                    started_tool = time.perf_counter()

                    try:
                        self._set_state(AgentLifecycle.EXECUTING, f"Execute tool: {func_name}...")
                        tool_result = await self.tool_registry.run_tool(tool_call)
                    finally:
                        self._set_state(AgentLifecycle.THINKING)

                    tool_duration_ms = round((time.perf_counter() - started_tool) * 1000.0, 2)
                    policy_denied = False

                    if audit_log is not None:
                        deny_after = audit_log.summary()["deny"]
                        if deny_after > deny_before:
                            policy_denied = True
                            recent_entries = audit_log.list_entries(limit=10)
                            latest_deny = next(
                                (
                                    e
                                    for e in reversed(recent_entries)
                                    if e.decision == AuditDecision.DENY
                                ),
                                None,
                            )
                            yield _emit(
                                AgentEventType.POLICY_DENIED,
                                {
                                    "tool_name": func_name,
                                    "tool_call_id": tool_call_id,
                                    "method": latest_deny.method.value if latest_deny else "",
                                    "rpc_id": latest_deny.rpc_id if latest_deny else "",
                                    "reason": latest_deny.reason if latest_deny else tool_result,
                                },
                            )

                    yield _emit(
                        AgentEventType.TOOL_CALL_COMPLETED,
                        {
                            "tool_name": func_name,
                            "tool_call_id": tool_call_id,
                            "ok": (not policy_denied) and (not tool_result.startswith("Error:")),
                            "duration_ms": tool_duration_ms,
                            "output_preview": tool_result[:300],
                        },
                    )

                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": tool_result,
                    }
                    self.memory.add_message(tool_msg)

                if cancelled_in_tools:
                    break

            if not cancelled:
                yield _emit(
                    AgentEventType.TASK_COMPLETED,
                    {"iterations": iteration},
                )

        finally:
            self._set_state(AgentLifecycle.IDLE)
            self.session_state.clear_status("agent")

    async def run(
        self,
        cancel_event: asyncio.Event | None = None,
        max_tool_iterations: int = 25,
    ) -> AsyncGenerator[str, None]:
        """Backward-compatible text projection over `run_events()`."""
        async for event in self.run_events(
            cancel_event=cancel_event,
            max_tool_iterations=max_tool_iterations,
        ):
            if event.event_type == AgentEventType.AGENT_THOUGHT:
                delta = str(event.data.get("delta", ""))
                if delta:
                    yield delta
            elif event.event_type == AgentEventType.TOOL_CALL_STARTED:
                display = str(event.data.get("display", ""))
                if display:
                    yield f"{display}\n"
            elif event.event_type == AgentEventType.TASK_CANCELLED:
                msg = str(event.data.get("message", "Agent execution cancelled."))
                yield f"[yellow]{msg}[/yellow]\n"

    def is_busy(self) -> bool:
        """Check if the agent is currently busy."""
        return self.state in (
            AgentLifecycle.THINKING,
            AgentLifecycle.EXECUTING,
            AgentLifecycle.AWAITING_CONFIRMATION,
        )

    def _set_state(self, new_state: AgentLifecycle, detail: str | None = None) -> None:
        """Update internal lifecycle state and refresh session status line."""
        self.state = new_state
        msg = f"[{new_state.name}] {detail}" if detail else new_state.name
        self.session_state.set_status("agent", msg)
