import inspect
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cleankoda.agent import Agent
from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.control_plane.storage import ControlPlaneStorage
from cleankoda.prompts import USER_PROMPT_PLAN
from cleankoda.shared.events import AgentEventType
from cleankoda.state import (
    ActiveIssueContext,
    AgentActivity,
    clear_status,
    get_activity,
    get_active_issue,
    set_activity,
    set_status,
)
from cleankoda.tools.tool_registry import ToolRegistry

if TYPE_CHECKING:
    from cleankoda.tui import TUI


def sanitize_filename(text: str) -> str:
    """Sanitizes text for safe use as a filename component."""
    text = text.lower().strip()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9\-]", "", text)
    text = re.sub(r"-+", "-", text)
    text = text.strip("-")
    return text or "plan"


def is_tool_call_display(chunk: str, registry_inst: ToolRegistry) -> bool:
    """Determines whether a chunk string emitted during agent execution represents a tool call."""
    stripped = chunk.strip()
    if "(" in stripped and stripped.endswith(")"):
        func_name = stripped.split("(", 1)[0].strip()
        schemas = registry_inst.get_schemas()
        registered_names = {
            s.get("function", {}).get("name") if s.get("type") == "function" else s.get("name")
            for s in schemas
        }
        if func_name in registered_names:
            return True
    return False


def _append_tui_text(tui: Any, text: str) -> None:
    """Append text to a TUI instance (using append_conversation when available)."""
    append_fn = getattr(tui, "append_conversation", None)
    if callable(append_fn) and type(tui).__name__ == "TUI":
        append_fn(text)
        return
    tui.conversation_area.text += text
    tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
    app = getattr(tui, "app", None)
    if app:
        app.invalidate()


async def create_plan_with_tui(
    tui: "TUI",
    agent: Agent,
    active_issue: ActiveIssueContext | None,
    goal_arg: str,
) -> list[str]:
  """Execute the agent in TUI mode, render structured tool events, and collect the final plan."""
  current_turn_chunks: list[str] = []

  target_desc = (
      f"#{active_issue.id} ({active_issue.title})"
      if active_issue
      else f"'{goal_arg}'"
  )
  user_msg = (
      f"> /plan {goal_arg}\n\n  [Planer] Generating implementation plan for"
      f" {target_desc}...\n"
  )
  _append_tui_text(tui, f"\n\n{user_msg}")

  cancel_ev = getattr(tui, "cancel_event", None)

  if inspect.isasyncgenfunction(getattr(agent, "run_events", None)):
    async for event in agent.run_events(cancel_event=cancel_ev):
      if event.event_type == AgentEventType.TOOL_CALL_STARTED:
        current_turn_chunks.clear()
        display = str(event.data.get("display", "")).strip()
        _append_tui_text(tui, f"  ⚙ [Tool] {display}\n")
      elif event.event_type == AgentEventType.POLICY_DENIED:
        reason = str(event.data.get("reason", "Policy denied"))
        _append_tui_text(tui, f"  ✖ [Policy DENY] {reason}\n")
      elif event.event_type == AgentEventType.AGENT_THOUGHT:
        delta = str(event.data.get("delta", ""))
        if delta:
          current_turn_chunks.append(delta)
  else:
    async for chunk in agent.run(cancel_event=cancel_ev):
      if is_tool_call_display(chunk, agent.tool_registry):
        current_turn_chunks.clear()
        _append_tui_text(tui, f"  ⚙ [Tool] {chunk.strip()}\n")
      else:
        current_turn_chunks.append(chunk)

  return current_turn_chunks


async def create_plan_headless(agent: Agent) -> list[str]:
  """Execute the agent in headless mode and collect only the final plan output."""
  current_turn_chunks: list[str] = []

  if inspect.isasyncgenfunction(getattr(agent, "run_events", None)):
    async for event in agent.run_events():
      if event.event_type == AgentEventType.TOOL_CALL_STARTED:
        current_turn_chunks.clear()
      elif event.event_type == AgentEventType.AGENT_THOUGHT:
        delta = str(event.data.get("delta", ""))
        if delta:
          current_turn_chunks.append(delta)
  else:
    async for chunk in agent.run():
      if is_tool_call_display(chunk, agent.tool_registry):
        current_turn_chunks.clear()
      else:
        current_turn_chunks.append(chunk)

  return current_turn_chunks


@registry.register(
    "plan",
    description=(
        "Create a step-by-step implementation plan incorporating active issue"
        " context"
    ),
    usage="/plan [goal]",
)
async def cmd_plan(args: list[str], ctx: CommandContext) -> CommandResult:
  """Slash-command handler for /plan generating an implementation plan saved to disk."""
  active_issue = get_active_issue()
  goal_arg = " ".join(args).strip() if args else ""

  if not active_issue and not goal_arg:
    return CommandResult(
        output=(
            "No active issue set and no goal specified. "
            "Use '/issue' to select an active issue or provide a goal"
            " description: '/plan <goal>'."
        )
    )

  # DRY: Issue-Details NICHT wiederholen, da sie bereits im System-Prompt verankert sind.
  additional_focus = (
      f"\n### Specific Focus / Directive:\n{goal_arg}\n" if goal_arg else ""
  )

  prompt = USER_PROMPT_PLAN.format(additional_focus=additional_focus)
  ctx.memory.add_user(prompt)

  clear_status("action_hint")
  set_activity(AgentActivity.PLANNING)
  try:
      if ctx.agent:
        app = ctx.app
        tui = getattr(app, "tui", None) if app else None

        if tui:
          plan_chunks = await create_plan_with_tui(
              tui, ctx.agent, active_issue, goal_arg
          )
        else:
          plan_chunks = await create_plan_headless(ctx.agent)

        full_plan = "".join(plan_chunks).strip()

        if full_plan:
          workspace_path = (
              ctx.agent.sandbox.workspace
              if (ctx.agent and ctx.agent.sandbox)
              else Path.cwd()
          )
          storage = ControlPlaneStorage.for_workspace(workspace_path)
          storage.plans_dir.mkdir(parents=True, exist_ok=True)

          if active_issue:
            safe_title = sanitize_filename(active_issue.title)
            target_file = storage.plan_file_for(safe_title, active_issue.id)
          else:
            safe_title = sanitize_filename(goal_arg[:30])
            target_file = storage.plan_file_for(safe_title)

          target_file.write_text(full_plan, encoding="utf-8")

          set_activity(AgentActivity.REVIEWING_PLAN, "Plan ready for review")
          set_status(
              "action_hint",
              "Run '/execute' to start, type feedback to refine, or '/abort' to discard",
          )

          plan_location = str(target_file)
          success_msg = (
              "\n  ✓ Implementation plan successfully generated and saved:\n"
              f"    → {plan_location}\n"
          )
          if tui:
            tui.conversation_area.text += success_msg
            tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
            app.invalidate()
          else:
            return CommandResult(output=f"{full_plan}\n\nSaved to {plan_location}")

          return CommandResult(output=None)
        else:
          err_msg = (
              "\n  ✗ Error: Agent completed work but returned an empty plan."
          )
          if tui:
            tui.conversation_area.text += err_msg
            tui.conversation_area.buffer.cursor_position = len(tui.conversation_area.text)
            app.invalidate()
          return CommandResult(output=err_msg)

      return CommandResult(output=prompt)
  finally:
      if get_activity() != AgentActivity.REVIEWING_PLAN:
          set_activity(AgentActivity.IDLE)
