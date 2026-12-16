"""Write-file tool delegating exclusively through the Control Plane RPC boundary."""

from typing import Any

from cleankoda.sandbox import Sandbox
from cleankoda.shared.protocol import RpcMethod
from cleankoda.tools.tool_base import Tool


class WriteFile(Tool):
    """Agent tool for writing text files inside the sandbox via typed `fs.write` RPC."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox

    @property
    def schema(self) -> list[dict[str, Any]]:
        """OpenAI / LiteLLM Tool Schema definition."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Create or overwrite a text file with the given content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Path of the file to write",
                            },
                            "content": {
                                "type": "string",
                                "description": "Full contents of the file",
                            },
                        },
                        "required": ["path", "content"],
                    },
                },
            },
        ]

    async def execute(self, path: str, content: str) -> str:
        """Write a file inside the active sandbox via the policy-gated `fs.write` RPC."""
        response = await self.sandbox.execute_rpc(
            RpcMethod.FS_WRITE,
            {"path": path, "content": content},
        )
        if not response.ok:
            return f"Error: {response.error or f'Unable to write file {path!r}.'}"
        return f"Successfully wrote {len(content)} characters to '{path}'."
