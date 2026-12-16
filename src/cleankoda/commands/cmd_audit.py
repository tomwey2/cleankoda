"""Slash-command handler for /audit displaying Control Plane policy & RPC audit records."""

from cleankoda.commands.command_registry import CommandContext, CommandResult, registry


@registry.register(
    "audit",
    description="Show recent Control Plane Policy Engine ALLOW/DENY audit records",
    usage="/audit [limit]",
)
async def cmd_audit(args: list[str], ctx: CommandContext) -> CommandResult:
    """Display recent RPC audit entries from the active sandbox's PolicyEngine."""
    sandbox = getattr(ctx.agent, "sandbox", None) if ctx and ctx.agent else None
    if sandbox is None or not hasattr(sandbox, "audit_log"):
        return CommandResult(output="Error: Audit log is not available in command context.")

    limit = 20
    if args:
        try:
            parsed = int(args[0].strip())
            if parsed <= 0:
                return CommandResult(output="Error: Limit must be a positive integer.")
            limit = min(parsed, 200)
        except ValueError:
            return CommandResult(output=f"Error: Invalid limit '{args[0]}'. Expected an integer.")

    summary = sandbox.audit_log.summary()
    entries = sandbox.audit_log.list_entries(limit=limit)

    lines = [
        "Control Plane RPC Audit Log",
        f"Total: {summary['total']} | ALLOW: {summary['allow']} | DENY: {summary['deny']}",
    ]
    if not entries:
        lines.append("(No RPC audit records yet)")
        return CommandResult(output="\n".join(lines))

    lines.append("-" * 72)
    for entry in entries:
        ts = entry.timestamp.strftime("%H:%M:%S")
        exit_str = "-" if entry.exit_code is None else str(entry.exit_code)
        detail = f" ({entry.reason})" if entry.reason and entry.reason != "ok" else ""
        lines.append(
            f"[{ts}] {entry.decision.value:<5} {entry.method.value:<12} "
            f"exit={exit_str:<3} {entry.duration_ms:>7.1f}ms{detail}"
        )

    return CommandResult(output="\n".join(lines))
