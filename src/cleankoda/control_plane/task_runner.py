"""Asynchronous Control Plane task runner driving ephemeral Claim -> Seed -> Run -> Harvest -> Destroy."""

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from uuid import uuid4

from cleankoda.agent import Agent
from cleankoda.config import AppConfig
from cleankoda.control_plane.event_hub import TaskEventHub
from cleankoda.control_plane.sandbox_manager import SandboxLifecycleManager
from cleankoda.control_plane.workspace_sync import harvest_workspace_changes
from cleankoda.llm import LLMService
from cleankoda.memory import Memory
from cleankoda.prompts import SYSTEM_PROMPT
from cleankoda.sandbox import Sandbox
from cleankoda.shared.events import AgentEventType
from cleankoda.shared.models import TaskSnapshot, TaskStatus
from cleankoda.shared.protocol import RpcMethod
from cleankoda.state import SessionState
from cleankoda.tools import Bash, Glob, ListDir, ReadFile, WriteFile

LLMServiceFactory = Callable[[AppConfig, SessionState], LLMService]


@dataclass
class _TaskRecord:
    snapshot: TaskSnapshot
    hub: TaskEventHub
    cancel_event: asyncio.Event
    asyncio_task: asyncio.Task[None] | None = None


class ControlPlaneTaskRunner:
    """Executes remote coding tasks inside ephemeral sandboxes with resumable event streaming."""

    def __init__(
        self,
        manager: SandboxLifecycleManager,
        base_config: AppConfig | None = None,
        llm_service_factory: LLMServiceFactory | None = None,
        max_tasks_history: int = 200,
    ) -> None:
        self.manager: SandboxLifecycleManager = manager
        self._base_config: AppConfig = base_config or AppConfig()
        self._llm_service_factory: LLMServiceFactory | None = llm_service_factory
        self._tasks: dict[str, _TaskRecord] = {}
        self._task_order: deque[str] = deque(maxlen=max_tasks_history)

    def submit_task(
        self,
        prompt: str,
        *,
        seed_files: dict[str, str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        max_tool_iterations: int = 25,
    ) -> TaskSnapshot:
        """Accept a task immediately (202 Accepted semantics) and launch background execution."""
        task_id = f"task-{uuid4().hex[:10]}"
        task_cfg = self._base_config.model_copy(deep=True)
        if provider:
            task_cfg.provider = provider
        if model:
            task_cfg.model = model

        snapshot = TaskSnapshot(
            task_id=task_id,
            status=TaskStatus.QUEUED,
            prompt=prompt,
            model=task_cfg.litellm_model_identifier,
            isolation_level=self.manager.driver.isolation_level,
        )
        hub = TaskEventHub(task_id=task_id)
        cancel_event = asyncio.Event()
        record = _TaskRecord(snapshot=snapshot, hub=hub, cancel_event=cancel_event)

        if len(self._task_order) == self._task_order.maxlen:
            evicted = self._task_order[0]
            self._tasks.pop(evicted, None)
        self._task_order.append(task_id)
        self._tasks[task_id] = record

        record.asyncio_task = asyncio.create_task(
            self._execute_task(
                record=record,
                task_cfg=task_cfg,
                seed_files=seed_files or {},
                max_tool_iterations=max_tool_iterations,
            )
        )
        return snapshot.model_copy(deep=True)

    async def _execute_task(
        self,
        record: _TaskRecord,
        task_cfg: AppConfig,
        seed_files: dict[str, str],
        max_tool_iterations: int,
    ) -> None:
        snapshot = record.snapshot
        hub = record.hub
        sandbox_id: str | None = None
        destroy_reason = "task_completed"

        snapshot.status = TaskStatus.RUNNING
        snapshot.started_at = datetime.now(timezone.utc)

        try:
            sbx_summary = await self.manager.claim_sandbox(owner=snapshot.task_id)
            sandbox_id = sbx_summary.sandbox_id
            snapshot.sandbox_id = sandbox_id
            snapshot.sandbox_boot_mode = sbx_summary.boot_mode
            snapshot.sandbox_provision_ms = sbx_summary.provision_ms
            snapshot.isolation_level = sbx_summary.isolation_level

            hub.publish(
                AgentEventType.SANDBOX_CLAIMED,
                {
                    "sandbox_id": sandbox_id,
                    "boot_mode": sbx_summary.boot_mode.value if sbx_summary.boot_mode else None,
                    "provision_ms": sbx_summary.provision_ms,
                    "isolation_level": sbx_summary.isolation_level.value,
                    "network_policy": sbx_summary.network_policy.value,
                },
            )

            # Seed optional initial workspace files through PolicyEngine + RPC
            initial_hashes: dict[str, str] = {}
            original_contents: dict[str, str] = {}
            for rel_path, content in sorted(seed_files.items()):
                write_resp = await self.manager.execute_rpc(
                    sandbox_id,
                    RpcMethod.FS_WRITE,
                    {"path": rel_path, "content": content},
                )
                if not write_resp.ok:
                    raise PermissionError(
                        f"Failed to seed file '{rel_path}': {write_resp.error or 'denied'}"
                    )
                initial_hashes[rel_path] = hashlib.sha256(content.encode("utf-8")).hexdigest()
                original_contents[rel_path] = content

            session_state = SessionState()
            memory = Memory(system_prompt=SYSTEM_PROMPT)
            memory.add_user(snapshot.prompt)

            sandbox_facade = Sandbox(
                workspace=Path.cwd(),
                default_image_id=sbx_summary.image_id,
                lifecycle_manager=self.manager,
                ephemeral_workspace=True,
            )
            sandbox_facade._managed_sandbox_id = sandbox_id

            llm_service = (
                self._llm_service_factory(task_cfg, session_state)
                if self._llm_service_factory is not None
                else LLMService(app_config=task_cfg, session_state=session_state)
            )

            agent = Agent(
                memory=memory,
                tools=[
                    Glob(sandbox=sandbox_facade),
                    ReadFile(sandbox=sandbox_facade),
                    WriteFile(sandbox=sandbox_facade),
                    ListDir(sandbox=sandbox_facade),
                    Bash(sandbox=sandbox_facade),
                ],
                sandbox=sandbox_facade,
                session_state=session_state,
                app_config=task_cfg,
                llm_service=llm_service,
            )

            output_chunks: list[str] = []
            async for event in agent.run_events(
                cancel_event=record.cancel_event,
                max_tool_iterations=max_tool_iterations,
                task_id=snapshot.task_id,
                event_hub=hub,
            ):
                if event.event_type == AgentEventType.AGENT_THOUGHT:
                    delta = str(event.data.get("delta", ""))
                    if delta:
                        output_chunks.append(delta)

            snapshot.output_text = "".join(output_chunks)

            # Harvest validated changes before ephemeral teardown
            harvest = await harvest_workspace_changes(
                self.manager,
                sandbox_id,
                initial_hashes=initial_hashes,
                original_contents=original_contents,
            )
            snapshot.harvested_files = harvest.files
            snapshot.added_files = harvest.added
            snapshot.modified_files = harvest.modified
            snapshot.deleted_files = harvest.deleted
            snapshot.unified_diff = harvest.unified_diff

            if harvest.added or harvest.modified or harvest.deleted:
                hub.publish(
                    AgentEventType.ARTIFACT_HARVESTED,
                    {
                        "added": harvest.added,
                        "modified": harvest.modified,
                        "deleted": harvest.deleted,
                        "files_count": len(harvest.files),
                    },
                )

            if record.cancel_event.is_set():
                snapshot.status = TaskStatus.CANCELLED
                destroy_reason = "task_cancelled"
            else:
                snapshot.status = TaskStatus.COMPLETED
                destroy_reason = "task_completed"

        except asyncio.CancelledError:
            snapshot.status = TaskStatus.CANCELLED
            destroy_reason = "task_cancelled"
            hub.publish(AgentEventType.TASK_CANCELLED, {"message": "Task cancelled."})
            raise
        except Exception as exc:
            snapshot.status = TaskStatus.FAILED
            snapshot.error = str(exc)
            destroy_reason = "task_failed"
            hub.publish(AgentEventType.TASK_FAILED, {"error": str(exc)})
        finally:
            if sandbox_id is not None:
                await self.manager.destroy_sandbox(sandbox_id, reason=destroy_reason)
                snapshot.sandbox_destroyed = True
                hub.publish(
                    AgentEventType.SANDBOX_DESTROYED,
                    {"sandbox_id": sandbox_id, "reason": destroy_reason},
                )
            snapshot.completed_at = datetime.now(timezone.utc)
            snapshot.events_count = hub.latest_seq
            hub.close()

    def get_task(self, task_id: str) -> TaskSnapshot | None:
        """Return a snapshot copy for a task ID, or None if not found."""
        record = self._tasks.get(task_id)
        if record is None:
            return None
        snap = record.snapshot.model_copy(deep=True)
        snap.events_count = record.hub.latest_seq
        return snap

    def list_tasks(self, limit: int = 50) -> list[TaskSnapshot]:
        """Return recent task snapshots ordered newest-first."""
        ids = list(reversed(self._task_order))[: max(0, limit)]
        result: list[TaskSnapshot] = []
        for task_id in ids:
            snap = self.get_task(task_id)
            if snap is not None:
                result.append(snap)
        return result

    def get_event_hub(self, task_id: str) -> TaskEventHub | None:
        """Return the TaskEventHub for streaming/replaying task events."""
        record = self._tasks.get(task_id)
        return record.hub if record is not None else None

    async def cancel_task(self, task_id: str) -> TaskSnapshot | None:
        """Request cancellation of a running task."""
        record = self._tasks.get(task_id)
        if record is None:
            return None
        record.cancel_event.set()
        return self.get_task(task_id)

    async def shutdown(self) -> None:
        """Cancel and await all running background tasks cleanly."""
        running: list[asyncio.Task[None]] = []
        for record in list(self._tasks.values()):
            record.cancel_event.set()
            if record.asyncio_task is not None and not record.asyncio_task.done():
                record.asyncio_task.cancel()
                running.append(record.asyncio_task)
        if running:
            await asyncio.gather(*running, return_exceptions=True)
