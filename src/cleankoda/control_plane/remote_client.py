"""Thin async HTTP + Resumable SSE client for connecting to a remote cleankoda Control Plane."""

from collections.abc import AsyncGenerator
from typing import Any

import httpx

from cleankoda.shared.events import AgentEvent
from cleankoda.shared.models import TaskSnapshot


class RemoteControlPlaneClient:
    """Async client speaking REST + Resumable SSE to a remote cleankoda Control Plane Gateway."""

    def __init__(
        self,
        base_url: str,
        api_token: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.base_url: str = base_url.rstrip("/")
        self._api_token: str | None = api_token
        self._timeout_s: float = timeout_s

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        if extra:
            headers.update(extra)
        return headers

    async def health(self) -> dict[str, Any]:
        """Query the remote Control Plane readiness & isolation health probe."""
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            resp = await client.get(f"{self.base_url}/health", headers=self._headers())
            resp.raise_for_status()
            return dict(resp.json())

    async def submit_task(
        self,
        prompt: str,
        *,
        seed_files: dict[str, str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        max_tool_iterations: int = 25,
    ) -> dict[str, Any]:
        """Submit a coding task to the remote Control Plane (HTTP 202)."""
        payload: dict[str, Any] = {
            "prompt": prompt,
            "seed_files": seed_files or {},
            "max_tool_iterations": max_tool_iterations,
        }
        if provider:
            payload["provider"] = provider
        if model:
            payload["model"] = model

        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            resp = await client.post(
                f"{self.base_url}/api/v1/tasks",
                json=payload,
                headers=self._headers(),
            )
            resp.raise_for_status()
            return dict(resp.json())

    async def get_task(self, task_id: str) -> TaskSnapshot:
        """Fetch the authoritative TaskSnapshot (including harvested files & diff)."""
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            resp = await client.get(
                f"{self.base_url}/api/v1/tasks/{task_id}",
                headers=self._headers(),
            )
            resp.raise_for_status()
            return TaskSnapshot.model_validate(resp.json())

    async def stream_task_events(
        self,
        task_id: str,
        after_seq: int = 0,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Stream structured AgentEvent objects from a remote task's Resumable SSE endpoint."""
        headers = self._headers({"Accept": "text/event-stream"})
        if after_seq > 0:
            headers["Last-Event-ID"] = str(after_seq)

        url = f"{self.base_url}/api/v1/tasks/{task_id}/stream"
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream(
                "GET",
                url,
                params={"after_seq": after_seq},
                headers=headers,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        raw_json = line[len("data: ") :].strip()
                        if raw_json:
                            yield AgentEvent.model_validate_json(raw_json)
