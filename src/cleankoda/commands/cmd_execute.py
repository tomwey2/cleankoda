"""Slash-command handler for /execute running plan tasks step-by-step with HITL review checkpoints."""

import inspect
from pathlib import Path
import re
from typing import Any

from cleankoda.commands.cmd_plan import _append_tui_text, is_tool_call_display, sanitize_filename
from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.control_plane.storage import ControlPlaneStorage
from cleankoda.plans.manager import PlanManager, PlanTask
from cleankoda.prompts import USER_PROMPT_EXECUTE
from cleankoda.shared.events import AgentEventType
from cleankoda.shared.protocol import RpcMethod
from cleankoda.state import (
    AgentActivity,
    clear_status,
    get_activity,
    get_active_issue,
    set_activity,
    set_error_state,
    set_status,
)

REVIEW_PHASE_KEYWORDS = re.compile(
    r"(?i)red phase|green phase|service|controller|test|implementation|config|setup"
)


async def get_workspace_diff(agent: Any | None) -> str:
    """Fetch compact git status and diff output through the Control Plane RPC boundary.

    Args:
        agent: Agent instance with sandbox RPC access.

    Returns:
        Formatted git status and diff text, truncated to max 1,500 chars.
    """
    sandbox = getattr(agent, "sandbox", None) if agent else None
    if sandbox is None:
        return "(No sandbox environment available for diff)"

    status_resp = await sandbox.execute_rpc(
        RpcMethod.EXEC_SHELL,
        {"command": "git status -s"},
        timeout_s=10.0,
    )
    diff_resp = await sandbox.execute_rpc(
        RpcMethod.EXEC_SHELL,
        {"command": "git diff"},
        timeout_s=15.0,
    )

    status_out = status_resp.stdout.strip()
    diff_out = diff_resp.stdout.strip()

    status_str = f"--- Git Status ---\n{status_out}\n" if status_out else "--- Git Status ---\n(Clean working tree)\n"
    diff_str = f"--- Git Diff ---\n{diff_out}\n" if diff_out else ""

    combined = f"{status_str}{diff_str}".strip()
    if len(combined) > 1500:
        combined = combined[:1450] + "\n[... diff truncated at 1,500 chars ...]"

    return combined


def should_request_review(
    previous_task: PlanTask | None, next_task: PlanTask | None
) -> bool:
    """Determine if execution should request a human-in-the-loop review.

    Triggers at phase boundaries when the completed phase matches key milestone keywords.

    Args:
        previous_task: The task that was executed previously (or None).
        next_task: The next task to be executed (or None).

    Returns:
        True if execution should pause for review, False otherwise.
    """
    if previous_task is None or next_task is None:
        return False
    if previous_task.phase == next_task.phase:
        return False

    return bool(REVIEW_PHASE_KEYWORDS.search(previous_task.phase)) or True


@registry.register(
    "execute",
    description="Execute open tasks from the implementation plan step-by-step or all at once",
    usage="/execute [all]",
)
async def cmd_execute(args: list[str], ctx: CommandContext) -> CommandResult:
    """Slash-command handler for /execute running plan tasks iteratively."""
    active_issue = get_active_issue()
    if not active_issue:
        return CommandResult(
            output="No active issue set. Use '/issue' to select an active issue before running '/execute'."
        )

    workspace_path = (
        ctx.agent.sandbox.workspace
        if (ctx.agent and ctx.agent.sandbox)
        else Path.cwd()
    )
    storage = ControlPlaneStorage.for_workspace(workspace_path)
    safe_title = sanitize_filename(active_issue.title)
    plan_path = storage.plan_file_for(safe_title, active_issue.id)

    plan_mgr = PlanManager(plan_path)
    if not plan_mgr.exists():
        return CommandResult(
            output=f"No implementation plan found at {plan_path}. Run '/plan' to generate one first."
        )

    run_all = bool(args and args[0].lower() in ("all", "--all"))

    app = ctx.app
    tui = getattr(app, "tui", None) if app else None

    previous_task: PlanTask | None = None
    tasks_executed = 0
    is_paused_for_review = False

    clear_status("action_hint")

    try:
        while True:
            tasks = plan_mgr.get_tasks()
            next_task = plan_mgr.get_next_task()

            if next_task is None:
                done_msg = "\n  ✓ All tasks in implementation plan have been completed!\n"
                if tui:
                    tui.conversation_area.text += done_msg
                    tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                    if app:
                        app.invalidate()
                clear_status("action_hint")
                set_activity(AgentActivity.IDLE)
                return CommandResult(output="All tasks in implementation plan completed!")

            total_tasks = len(tasks)

            # Check HITL Review Checkpoint at phase boundary
            if previous_task is not None and should_request_review(previous_task, next_task):
                is_paused_for_review = True
                milestone_phase = previous_task.phase
                milestone_banner = f"\n  ⏸ PHASE COMPLETED: {milestone_phase}\n"
                diff_summary = await get_workspace_diff(ctx.agent)
                indented_diff = "\n".join(f"    {line}" for line in diff_summary.splitlines())

                review_msg = (
                    f"{milestone_banner}\n{indented_diff}\n\n"
                    f"  ℹ Execution paused for review at milestone '{milestone_phase}'.\n"
                    f"    Next open task [{next_task.index + 1}/{total_tasks}]: {next_task.description}\n"
                    "    Resume anytime with /execute or /execute all.\n"
                )

                if tui:
                    tui.conversation_area.text += review_msg
                    tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                    if app:
                        app.invalidate()

                set_activity(AgentActivity.REVIEWING_CODE, f"Reviewing milestone: {milestone_phase}")
                set_status(
                    "action_hint",
                    "Run '/execute' to continue, type feedback to modify, or '/abort' to pause",
                )
                return CommandResult(
                    output=(
                        f"Execution paused for review at milestone '{milestone_phase}'. "
                        f"Next open task [{next_task.index + 1}/{total_tasks}]: {next_task.description}"
                    )
                )

            set_activity(AgentActivity.CODING, next_task.description)
            task_header = f"▶ [{next_task.index + 1}/{total_tasks}] Executing: {next_task.description}"

            if tui:
                tui.conversation_area.text += f"\n\n  {task_header}\n"
                tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                if app:
                    app.invalidate()

            plan_content = plan_mgr.read_content()
            prompt = USER_PROMPT_EXECUTE.format(
                task_description=next_task.description,
                plan_content=plan_content,
            )
            ctx.memory.add_user(prompt)

            if ctx.agent:
                cancel_ev = getattr(tui, "cancel_event", None) if tui else None
                if inspect.isasyncgenfunction(getattr(ctx.agent, "run_events", None)):
                    async for event in ctx.agent.run_events(cancel_event=cancel_ev):
                        if not tui:
                            continue
                        if event.event_type == AgentEventType.TOOL_CALL_STARTED:
                            display = str(event.data.get("display", "")).strip()
                            _append_tui_text(tui, f"  ⚙ [Tool] {display}\n")
                        elif event.event_type == AgentEventType.POLICY_DENIED:
                            reason = str(event.data.get("reason", "Policy denied"))
                            _append_tui_text(tui, f"  ✖ [Policy DENY] {reason}\n")
                        elif event.event_type == AgentEventType.AGENT_THOUGHT:
                            delta = str(event.data.get("delta", ""))
                            if delta:
                                _append_tui_text(tui, delta.replace("\n", "\n  "))
                else:
                    async for chunk in ctx.agent.run(cancel_event=cancel_ev):
                        if tui:
                            if is_tool_call_display(chunk, ctx.agent.tool_registry):
                                _append_tui_text(tui, f"  ⚙ [Tool] {chunk.strip()}\n")
                            else:
                                _append_tui_text(tui, chunk.replace("\n", "\n  "))

            plan_mgr.mark_task_completed(next_task)
            tasks_executed += 1

            completed_msg = (
                f"\n  ✓ Task completed & marked done in plan: {next_task.description}\n"
            )
            if tui:
                tui.conversation_area.text += completed_msg
                tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                if app:
                    app.invalidate()

            previous_task = next_task
            remaining_task = plan_mgr.get_next_task()

            if not remaining_task:
                finish_msg = "\n  ✓ All tasks in implementation plan have been completed!\n"
                if tui:
                    tui.conversation_area.text += finish_msg
                    tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                    if app:
                        app.invalidate()
                clear_status("action_hint")
                set_activity(AgentActivity.IDLE)
                return CommandResult(output="All tasks in implementation plan completed!")

            if not run_all:
                is_paused_for_review = True
                set_activity(AgentActivity.REVIEWING_CODE, f"Review step: {next_task.description}")
                set_status(
                    "action_hint",
                    "Run '/execute' to continue, type feedback to modify, or '/abort' to pause",
                )
                info_msg = (
                    f"\n  ℹ Task [{next_task.index + 1}/{total_tasks}] finished.\n"
                    f"    Next open task [{remaining_task.index + 1}/{total_tasks}]: {remaining_task.description}\n"
                    "    Run '/execute' or '/execute all' to continue.\n"
                )
                if tui:
                    tui.conversation_area.text += info_msg
                    tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
                    if app:
                        app.invalidate()
                return CommandResult(
                    output=f"Task {next_task.index + 1} completed. Next open task [{remaining_task.index + 1}/{total_tasks}]: {remaining_task.description}"
                )
    except Exception as e:
        set_error_state(str(e))
        raise
    finally:
        if not is_paused_for_review and get_activity() not in (
            AgentActivity.REVIEWING_CODE,
            AgentActivity.REVIEWING_PLAN,
            AgentActivity.ERROR,
        ):
            clear_status("action_hint")
            set_activity(AgentActivity.IDLE)
