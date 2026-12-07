import asyncio
import json
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import Float, FloatContainer, HSplit
from prompt_toolkit.widgets import Button, Dialog, RadioList

from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.memory import MemoryInFile, UsageRecord, UsageSummary
from cleankoda.state import get_session_state


def _format_archive_label(file_path: Path) -> str:
    """Build a concise human-readable label for an archived conversation file."""
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            msg_count = sum(
                1
                for m in data
                if isinstance(m, dict) and m.get("role") in ("user", "assistant")
            )
            usage = UsageSummary()
            for m in data:
                if isinstance(m, dict) and isinstance(m.get("usage"), dict):
                    usage.add(UsageRecord.from_dict(m["usage"]))
            if usage.requests > 0:
                return f"{file_path.name} ({msg_count} msgs, {usage.format_cost()})"
            return f"{file_path.name} ({msg_count} msgs)"
    except Exception:
        pass
    return file_path.name


def _resolve_archive_target(
    query: str,
    archives: list[Path],
) -> tuple[Path | None, str | None]:
    """Resolve a user-supplied index, filename, or substring to a single archive file."""
    cleaned = query.strip()
    if cleaned.isdigit():
        idx = int(cleaned)
        if 1 <= idx <= len(archives):
            return archives[idx - 1], None
        return None, f"Invalid conversation index '{cleaned}'. Valid range: 1-{len(archives)}."

    lowered = cleaned.lower()
    for path in archives:
        if path.name.lower() == lowered or path.stem.lower() == lowered:
            return path, None

    matches = [p for p in archives if lowered in p.name.lower()]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches[:5])
        return None, f"Multiple archived conversations match '{cleaned}': {names}"

    return None, f"Archived conversation not found: '{cleaned}'."


async def _show_tui_modal_resume_dialog(
    app: Application,
    float_container: FloatContainer,
    archives: list[Path],
) -> Path | None:
    """Display a floating TUI RadioList modal to choose an archived conversation."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Path | None] = loop.create_future()

    values = [(path, _format_archive_label(path)) for path in archives]
    radio_list = RadioList(values=values, default=archives[0])

    def on_ok() -> None:
        if not fut.done():
            fut.set_result(radio_list.current_value)

    def on_cancel() -> None:
        if not fut.done():
            fut.set_result(None)

    modal_kb = KeyBindings()

    @modal_kb.add("escape", eager=True)
    def _cancel(event) -> None:
        on_cancel()

    @modal_kb.add("enter")
    def _select(event) -> None:
        on_ok()

    dialog = Dialog(
        title="Resume Archived Conversation",
        body=radio_list,
        buttons=[
            Button("Resume", handler=on_ok),
            Button("Cancel", handler=on_cancel),
        ],
        width=75,
        with_background=True,
    )

    dialog_container = HSplit([dialog], key_bindings=modal_kb)
    dialog_float = Float(content=dialog_container)

    float_container.floats.append(dialog_float)
    original_focused = app.layout.current_window
    app.layout.focus(radio_list)
    app.invalidate()

    try:
        result = await fut
    finally:
        if dialog_float in float_container.floats:
            float_container.floats.remove(dialog_float)
        if original_focused:
            app.layout.focus(original_focused)
        app.invalidate()

    return result


async def select_conversation_interactive(
    ctx: CommandContext | None,
    archives: list[Path],
) -> Path | None:
    """Open the interactive TUI conversation picker if available."""
    app = ctx.app if ctx else None
    float_container = getattr(app, "float_container", None) if app else None

    if app and float_container:
        return await _show_tui_modal_resume_dialog(app, float_container, archives)
    return None


@registry.register(
    "resume",
    description="Resume a previously archived conversation",
    usage="/resume [number|filename]",
)
async def cmd_resume(args: list[str], ctx: CommandContext) -> CommandResult:
    """Slash-command handler for /resume."""
    if not isinstance(ctx.memory, MemoryInFile):
        return CommandResult(output="Error: File-backed memory is required for /resume.")

    archives = ctx.memory.list_archived_conversations()
    if not archives:
        return CommandResult(output="No archived conversations found.")

    selected: Path | None = None
    if args:
        query = " ".join(args).strip()
        selected, error_msg = _resolve_archive_target(query, archives)
        if error_msg is not None:
            return CommandResult(output=error_msg)
    else:
        app = ctx.app
        float_container = getattr(app, "float_container", None) if app else None
        if app and float_container:
            selected = await select_conversation_interactive(ctx, archives)
            if selected is None:
                return CommandResult(output="Resume cancelled.")
        else:
            lines = ["Archived Conversations:"]
            for idx, path in enumerate(archives, start=1):
                lines.append(f"  {idx}. {_format_archive_label(path)}")
            lines.append("Use '/resume <number|filename>' to load a conversation.")
            return CommandResult(output="\n".join(lines))

    if selected is None:
        return CommandResult(output="Resume cancelled.")

    success, archived_current = ctx.memory.resume_from_file(selected, archive_current=True)
    if not success:
        return CommandResult(output=f"Error: Failed to load conversation from {selected.name}.")

    get_session_state().notify()

    tui = getattr(ctx.app, "tui", None) if ctx.app else None
    if tui is not None and hasattr(tui, "render_conversation"):
        tui.render_conversation()

    if archived_current is not None:
        return CommandResult(
            output=(
                f"Previous conversation archived to {archived_current}. "
                f"Resumed conversation: {selected.name}"
            )
        )
    return CommandResult(output=f"Resumed conversation: {selected.name}")
