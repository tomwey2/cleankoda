"""Directory-listing tool delegating exclusively through the Control Plane RPC boundary."""

from typing import Any

from cleankoda.sandbox import Sandbox
from cleankoda.shared.protocol import RpcMethod
from cleankoda.tools.tool_base import Tool


class ListDir(Tool):
    """Agent tool for listing immediate directory entries via typed `fs.list` RPC."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox

    @property
    def schema(self) -> list[dict[str, Any]]:
        """OpenAI / LiteLLM Tool Schema definition."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_dir",
                    "description": (
                        "Lists only immediate, top-level contents of a single directory "
                        "(shallow / non-recursive). Use ONLY for inspecting the root structure "
                        "or specific single folders. Do NOT use this to search or hunt for "
                        "files across subdirectories—use 'glob' instead."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Directory to list, e.g. '.'",
                            },
                        },
                        "required": ["path"],
                    },
                },
            },
        ]

    async def execute(self, path: str = ".") -> str:
        """List directory contents inside the active sandbox via the policy-gated `fs.list` RPC."""
        response = await self.sandbox.execute_rpc(
            RpcMethod.FS_LIST,
            {"path": path},
        )
        if not response.ok:
            return f"Error: {response.error or f'Unable to list directory {path!r}.'}"

        entries = response.data.get("entries", [])
        if not entries:
            return "(Empty directory)"

        items: list[str] = []
        for entry in entries:
            name = str(entry.get("name", ""))
            prefix = "[DIR] " if entry.get("is_dir") else "      "
            items.append(f"{prefix}{name}")
        return "\n".join(items)
