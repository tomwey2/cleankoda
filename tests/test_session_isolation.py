"""Tests proving multi-session isolation and structured Agent.run_events() emission."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cleankoda.agent import Agent
from cleankoda.config import AppConfig
from cleankoda.control_plane import SessionContext, TaskEventHub
from cleankoda.its.config import IssueState
from cleankoda.memory import Memory
from cleankoda.sandbox import Sandbox
from cleankoda.shared import AgentEventType
from cleankoda.state import ActiveIssueContext, AgentActivity, get_session_state
from cleankoda.tools import ReadFile


def test_parallel_session_contexts_stay_strictly_isolated(tmp_path: Path) -> None:
    ws_a = tmp_path / "project_a"
    ws_b = tmp_path / "project_b"
    ws_a.mkdir()
    ws_b.mkdir()

    global_state = get_session_state()
    global_state.activity = AgentActivity.IDLE
    global_state.active_issue = None
    global_state.status_slots.clear()

    ctx_a = SessionContext.create(
        workspace=ws_a,
        app_config=AppConfig(workspace=ws_a, provider="openai", model="gpt-4o"),
        memory=Memory(system_prompt="Prompt A"),
    )
    ctx_b = SessionContext.create(
        workspace=ws_b,
        app_config=AppConfig(workspace=ws_b, provider="anthropic", model="claude-3-5-sonnet-latest"),
        memory=Memory(system_prompt="Prompt B"),
    )

    ctx_a.session_state.set_activity(AgentActivity.PLANNING, "Plan A")
    ctx_a.session_state.set_active_issue(
        ActiveIssueContext(id="A-1", title="Issue A", description="Desc A", state=IssueState.TODO)
    )
    ctx_a.session_state.set_status("agent", "Working on A")

    ctx_b.session_state.set_activity(AgentActivity.CODING, "Code B")
    ctx_b.session_state.set_status("agent", "Working on B")

    assert ctx_a.session_state.activity == AgentActivity.PLANNING
    assert ctx_b.session_state.activity == AgentActivity.CODING
    assert ctx_a.session_state.active_issue is not None
    assert ctx_a.session_state.active_issue.id == "A-1"
    assert ctx_b.session_state.active_issue is None
    assert ctx_a.app_config.model == "gpt-4o"
    assert ctx_b.app_config.model == "claude-3-5-sonnet-latest"

    # Neither isolated session polluted the module-global singleton
    assert global_state.activity == AgentActivity.IDLE
    assert global_state.active_issue is None
    assert global_state.status_slots == {}


def test_agent_run_events_emits_policy_denied_and_publishes_to_event_hub(tmp_path: Path) -> None:
    async def _run() -> None:
        ctx = SessionContext.create(
            workspace=tmp_path,
            app_config=AppConfig(workspace=tmp_path, provider="openai", model="gpt-4o"),
            memory=Memory(system_prompt="Test"),
            sandbox=Sandbox(workspace=tmp_path, default_image_id="host"),
        )
        ctx.memory.add_user("Read the .env file please")

        agent = Agent(
            memory=ctx.memory,
            tools=[ReadFile(sandbox=ctx.sandbox)],
            sandbox=ctx.sandbox,
            session_state=ctx.session_state,
            app_config=ctx.app_config,
        )

        call_num = 0

        async def _fake_stream(messages, tools=None, cancel_event=None, chunks_out=None, **kwargs):
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                if chunks_out is not None:
                    chunks_out.append({"marker": "tool_turn"})
                yield "Checking .env..."
            else:
                if chunks_out is not None:
                    chunks_out.append({"marker": "final_turn"})
                yield "Access to .env was denied by policy."

        def _fake_builder(chunks, messages=None):
            if chunks and chunks[0].get("marker") == "tool_turn":
                tool_call = SimpleNamespace(
                    id="call_env_1",
                    function=SimpleNamespace(name="read_file", arguments='{"path": ".env"}'),
                )
                msg = SimpleNamespace(
                    role="assistant",
                    content="Checking .env...",
                    tool_calls=[tool_call],
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
            msg = SimpleNamespace(
                role="assistant",
                content="Access to .env was denied by policy.",
                tool_calls=None,
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

        hub = TaskEventHub(task_id="task-policy-test")
        events = []

        with (
            patch.object(agent.llm_service, "stream_completion", side_effect=_fake_stream),
            patch("cleankoda.agent.stream_chunk_builder", side_effect=_fake_builder),
        ):
            async for event in agent.run_events(task_id="task-policy-test", event_hub=hub):
                events.append(event)
            hub.close()

        types = [e.event_type for e in events]
        assert types[0] == AgentEventType.TASK_STARTED
        assert AgentEventType.AGENT_THOUGHT in types
        assert AgentEventType.TOOL_CALL_STARTED in types
        assert AgentEventType.POLICY_DENIED in types
        assert AgentEventType.TOOL_CALL_COMPLETED in types
        assert types[-1] == AgentEventType.TASK_COMPLETED

        deny_event = next(e for e in events if e.event_type == AgentEventType.POLICY_DENIED)
        assert deny_event.data["tool_name"] == "read_file"
        assert "forbidden" in deny_event.data["reason"].lower()

        # Hub history matches emitted sequence numbers 1..N
        assert [e.seq for e in hub.history()] == list(range(1, len(events) + 1))

    asyncio.run(_run())
