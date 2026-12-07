from cleankoda.commands.command_registry import CommandContext, CommandResult, registry
from cleankoda.memory import UsageSummary


@registry.register(
    "cost",
    description="Show token usage and cost for the current conversation memory",
    usage="/cost",
)
def cmd_cost(args: list[str], ctx: CommandContext) -> CommandResult:
    usage = ctx.memory.get_usage_summary() if ctx.memory is not None else UsageSummary()
    lines = [
        "Conversation Usage & Cost (from memory):",
        f"  Requests:          {usage.requests}",
        f"  Prompt tokens:     {usage.prompt_tokens:,}",
        f"  Cached tokens:     {usage.cached_tokens:,}",
        f"  Completion tokens: {usage.completion_tokens:,}",
        f"  Total tokens:      {usage.total_tokens:,}",
        f"  Total cost:        {usage.format_cost()}",
    ]

    if usage.last_usage is not None:
        last = usage.last_usage
        last_cost = f"${last.cost_usd:.4f}" if last.cost_usd is not None else "n/a"
        lines.extend([
            "Last Turn:",
            f"  Model:             {last.model or 'unknown'}",
            f"  Prompt tokens:     {last.prompt_tokens:,}",
            f"  Cached tokens:     {last.cached_tokens:,}",
            f"  Completion tokens: {last.completion_tokens:,}",
            f"  Total tokens:      {last.total_tokens:,}",
            f"  Cost:              {last_cost}",
        ])

    return CommandResult(output="\n".join(lines))
