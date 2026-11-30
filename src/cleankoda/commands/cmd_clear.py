from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.state import get_session_state


@registry.register("clear", description="Clear memory and conversation history")
def cmd_clear(args: list[str], ctx: CommandContext) -> CommandResult:
    if ctx.memory:
        ctx.memory.clear(keep_system=True)
        get_session_state().notify()
    return CommandResult(output="Conversation memory cleared.")
