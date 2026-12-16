"""Read-file tool delegating exclusively through the Control Plane RPC boundary."""

from typing import Any

from cleankoda.sandbox import Sandbox
from cleankoda.shared.protocol import RpcMethod
from cleankoda.tools.tool_base import Tool


class ReadFile(Tool):
    """Agent tool for reading text files inside the sandbox via typed `fs.read` RPC."""

    def __init__(self, sandbox: Sandbox, max_chars: int = 50_000) -> None:
        self.sandbox = sandbox
        self.max_chars = max_chars

    @property
    def schema(self) -> list[dict[str, Any]]:
        """OpenAI / LiteLLM Tool Schema definition."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a text file and return its contents.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Path of the file to read",
                            },
                        },
                        "required": ["path"],
                    },
                },
            },
        ]

    async def execute(self, path: str) -> str:
        """Read a file inside the active sandbox via the policy-gated `fs.read` RPC."""
        response = await self.sandbox.execute_rpc(
            RpcMethod.FS_READ,
            {"path": path},
        )
        if not response.ok:
            return f"Error: {response.error or f'Unable to read file {path!r}.'}"

        content = str(response.data.get("content", ""))
        if len(content) > self.max_chars:
            return (
                content[: self.max_chars]
                + f"\n\n[... Truncated after {self.max_chars} characters ...]"
            )
        if response.truncated:
            return content + "\n\n[... Truncated at sandbox file byte limit ...]"
        return content
