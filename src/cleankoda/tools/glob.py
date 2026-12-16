"""Glob search tool delegating exclusively through the Control Plane RPC boundary."""

from typing import Any

from cleankoda.sandbox import Sandbox
from cleankoda.shared.protocol import RpcMethod
from cleankoda.tools.tool_base import Tool


class Glob(Tool):
    """Agent tool for discovering files across the sandbox workspace via typed `fs.glob` RPC."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox

    @property
    def schema(self) -> list[dict[str, Any]]:
        """OpenAI / LiteLLM Tool Schema definition."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "glob",
                    "description": (
                        "Primary tool for discovering and locating files across the repository"
                        " using patterns (e.g., '**/*.java', 'src/**/test*'). Searches recursively"
                        " in a single step."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {
                                "type": "string",
                                "description": (
                                    "Glob pattern to match files (e.g. '**/*.py',"
                                    " '**/*Test*.java')."
                                ),
                            },
                            "path": {
                                "type": "string",
                                "description": (
                                    "Optional relative base directory to search in"
                                    " (defaults to workspace root)."
                                ),
                                "default": ".",
                            },
                            "hidden": {
                                "type": "boolean",
                                "description": (
                                    "Whether to include hidden files/directories"
                                    " (starting with '.'). Defaults to false."
                                ),
                                "default": False,
                            },
                            "limit": {
                                "type": "integer",
                                "description": "Maximum number of results to return.",
                                "default": 100,
                            },
                        },
                        "required": ["pattern"],
                    },
                },
            }
        ]

    async def execute(
        self,
        pattern: str,
        path: str = ".",
        hidden: bool = False,
        limit: int = 100,
    ) -> str:
        """Search workspace files via the policy-gated `fs.glob` RPC."""
        response = await self.sandbox.execute_rpc(
            RpcMethod.FS_GLOB,
            {
                "pattern": pattern,
                "path": path,
                "hidden": hidden,
                "limit": limit,
            },
        )
        if not response.ok:
            return f"Error: {response.error or f'Error executing glob pattern {pattern!r}.'}"

        matches = [str(m) for m in response.data.get("matches", [])]
        if not matches:
            return f"No files matched pattern '{pattern}'."

        header = f"Found {len(matches)} matches"
        if response.truncated or len(matches) >= limit:
            header += f" (truncated at limit {limit})"
        return f"{header}:\n" + "\n".join(matches)
