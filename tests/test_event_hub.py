"""Unit tests for TaskEventHub resumable replay, multi-subscriber fan-out, and SSE formatting."""

import asyncio
import json

from cleankoda.control_plane import TaskEventHub
from cleankoda.shared import AgentEvent, AgentEventType


def test_agent_event_to_sse_format() -> None:
    event = AgentEvent(
        seq=7,
        task_id="task-42",
        event_type=AgentEventType.AGENT_THOUGHT,
        data={"delta": "hello"},
    )
    frame = event.to_sse()
    lines = frame.splitlines()
    assert lines[0] == "id: 7"
    assert lines[1] == "event: agent.thought"
    assert lines[2].startswith("data: ")
    payload = json.loads(lines[2][len("data: ") :])
    assert payload["seq"] == 7
    assert payload["task_id"] == "task-42"
    assert payload["data"] == {"delta": "hello"}
    assert frame.endswith("\n\n")


def test_event_hub_resumable_replay_and_live_fanout() -> None:
    async def _run() -> None:
        hub = TaskEventHub(task_id="task-stream-1")
        e1 = hub.publish(AgentEventType.TASK_STARTED, {"model": "test-model"})
        e2 = hub.publish(AgentEventType.AGENT_THOUGHT, {"delta": "Thinking..."})
        assert (e1.seq, e2.seq) == (1, 2)
        assert hub.latest_seq == 2

        received_full: list[int] = []
        received_resumed: list[int] = []

        async def _consume(after_seq: int, bucket: list[int]) -> None:
            async for ev in hub.subscribe(after_seq=after_seq):
                bucket.append(ev.seq)

        sub_full = asyncio.create_task(_consume(0, received_full))
        sub_resumed = asyncio.create_task(_consume(1, received_resumed))
        await asyncio.sleep(0.01)

        hub.publish(AgentEventType.TOOL_CALL_STARTED, {"tool_name": "read_file"})
        hub.publish(AgentEventType.TASK_COMPLETED, {"iterations": 1})
        hub.close()

        await asyncio.gather(sub_full, sub_resumed)

        assert received_full == [1, 2, 3, 4]
        assert received_resumed == [2, 3, 4]

        # Late subscriber after close still replays cleanly and terminates
        late: list[int] = []
        async for ev in hub.subscribe(after_seq=2):
            late.append(ev.seq)
        assert late == [3, 4]

    asyncio.run(_run())
