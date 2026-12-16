"""Bash execution tool delegating through the policy-gated Control Plane RPC boundary."""

import json
import re
from typing import Any

from cleankoda.sandbox import Sandbox
from cleankoda.shared.protocol import RpcMethod
from cleankoda.tools.tool_base import Tool

RE_ERROR = re.compile(
    r"(?i)error|fail|exception|fatal|traceback|compilation error"
)


def _prune_stream(text: str | None, exit_code: int) -> str:
    """Prune a single output stream based on exit code and line/character limits."""
    if not text:
        return ""

    lines = text.splitlines()

    if exit_code == 0:
        if len(lines) > 60:
            first_15 = lines[:15]
            last_35 = lines[-35:]
            omitted = len(lines) - 50
            res_lines = first_15 + [f"[... {omitted} lines omitted ...]"] + last_35
        else:
            res_lines = lines
    else:
        if len(lines) > 40:
            last_40 = lines[-40:]
            prefix_lines = lines[:-40]
            error_lines = [line for line in prefix_lines if RE_ERROR.search(line)][:30]
            omitted = len(lines) - 40 - len(error_lines)
            if omitted > 0:
                res_lines = error_lines + [f"[... {omitted} lines omitted ...]"] + last_40
            else:
                res_lines = error_lines + last_40
        else:
            res_lines = lines

    pruned = "\n".join(res_lines)
    if len(pruned) > 8000:
        pruned = pruned[:8000]

    return pruned


def prune_output(stdout: str, stderr: str, exit_code: int) -> tuple[str, str]:
    """Prune stdout and stderr streams based on exit code and line/character limits."""
    return _prune_stream(stdout, exit_code), _prune_stream(stderr, exit_code)


class Bash(Tool):
    """Agent tool for running shell commands in a sandbox via policy-gated `exec.shell` RPC."""

    def __init__(self, sandbox: Sandbox, timeout: int = 120) -> None:
        self.sandbox = sandbox
        self.timeout = timeout

    @property
    def schema(self) -> list[dict[str, Any]]:
        """OpenAI / LiteLLM Tool Schema definition."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": (
                        "Execute a shell command inside the project workspace "
                        "(e.g. running tests, linters, or build scripts) and return its trimmed output."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "The shell command to run",
                            },
                        },
                        "required": ["command"],
                    },
                },
            },
        ]

    async def execute(self, command: str) -> str:
        """Execute a shell command through the Control Plane RPC boundary and prune output."""
        clean_cmd = command.strip()
        response = await self.sandbox.execute_rpc(
            RpcMethod.EXEC_SHELL,
            {"command": clean_cmd},
            timeout_s=float(self.timeout),
        )

        exit_code = response.exit_code
        pruned_stdout, pruned_stderr = prune_output(response.stdout, response.stderr, exit_code)

        combined_parts = [part for part in (pruned_stdout.strip(), pruned_stderr.strip()) if part]
        if combined_parts:
            combined_output = "\n".join(combined_parts)
        elif response.error:
            combined_output = response.error
        else:
            combined_output = "(No output)"

        pruned_output, _ = prune_output(combined_output, "", exit_code)

        return json.dumps(
            {
                "success": response.ok,
                "exit_code": exit_code,
                "output": pruned_output,
                "stdout": pruned_stdout,
                "stderr": pruned_stderr,
                "truncated": response.truncated,
                "timed_out": response.timed_out,
            },
            ensure_ascii=False,
        )
