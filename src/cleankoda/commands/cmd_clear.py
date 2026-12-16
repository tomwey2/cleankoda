"""Slash-command handler for /clear archiving conversation memory and resetting sandbox state."""

from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.memory import MemoryInFile
from cleankoda.state import get_session_state


@registry.register("clear", description="Archive current conversation and clear memory")
async def cmd_clear(args: list[str], ctx: CommandContext) -> CommandResult:
    """Archive current conversation, clear memory, and rotate any tainted ephemeral sandbox."""
    archived_path = None
    if ctx.memory:
        if isinstance(ctx.memory, MemoryInFile):
            archived_path = ctx.memory.archive()
        ctx.memory.clear(keep_system=True)
        get_session_state().notify()

    sandbox = getattr(ctx.agent, "sandbox", None) if ctx and ctx.agent else None
    if sandbox is not None and hasattr(sandbox, "reset_session"):
        await sandbox.reset_session(reason="conversation_cleared")

    tui = getattr(ctx.app, "tui", None) if ctx.app else None
    if tui is not None and hasattr(tui, "render_conversation"):
        tui.render_conversation()

    if archived_path is not None:
        return CommandResult(
            output=f"Conversation archived to {archived_path}. Conversation memory cleared."
        )
    return CommandResult(output="Conversation memory cleared.")
