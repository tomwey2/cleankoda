import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from cleankoda.agent import Agent
from cleankoda.llm import LLMService
from cleankoda.memory import Memory, MemoryInFile
from cleankoda.sandbox import Sandbox
from cleankoda.state import SessionState, get_session_state
from cleankoda.tools import Bash, ListDir, ReadFile, ToolRegistry, WriteFile


class TestAgentLoop(unittest.TestCase):

    def test_agent_class_instantiation(self):
        mem = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        tools = [
            ListDir(workspace=Path.cwd()),
            ReadFile(workspace=Path.cwd()),
            WriteFile(workspace=Path.cwd()),
            Bash(sandbox=sb),
        ]
        agent = Agent(
            memory=mem,
            tools=tools,
            sandbox=sb,
        )
        self.assertEqual(agent.memory, mem)
        self.assertEqual(agent.sandbox, sb)
        self.assertIsInstance(agent.llm_service, LLMService)
        self.assertIsInstance(agent.tool_registry, ToolRegistry)

    def test_run_agent_basic_completion(self):
        async def _test():
            mem = Memory(system_prompt="Test")
            mem.add_user("Hello agent")

            async def mock_stream_llm(messages, **kwargs):
                chunks_out = kwargs.get("chunks_out")
                if chunks_out is not None:
                    chunks_out.append({
                        "id": "1",
                        "object": "chat.completion.chunk",
                        "created": 12345,
                        "model": "gpt-4o",
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant", "content": "Hello user!"},
                            "finish_reason": "stop"
                        }]
                    })
                yield "Hello user!"

            with patch("cleankoda.agent.LLMService.stream_completion", side_effect=mock_stream_llm):
                tokens = []
                sb = Sandbox(default_image_id=None, workspace=Path.cwd())
                tools = [
                    ListDir(workspace=Path.cwd()),
                    ReadFile(workspace=Path.cwd()),
                    WriteFile(workspace=Path.cwd()),
                    Bash(sandbox=sb),
                ]
                agent = Agent(memory=mem, tools=tools, sandbox=sb)
                async for token in agent.run():
                    tokens.append(token)

            self.assertEqual("".join(tokens), "Hello user!")
            self.assertEqual(mem.messages[-1]["role"], "assistant")
            self.assertEqual(mem.messages[-1]["content"], "Hello user!")

        asyncio.run(_test())

    def test_run_agent_custom_tools_and_cancellation(self):
        async def _test():
            mem = Memory(system_prompt="Test")
            cancel_event = asyncio.Event()

            async def mock_stream_llm(messages, **kwargs):
                self.assertEqual(kwargs.get("tools"), [{"type": "function", "function": {"name": "custom_tool"}}])
                yield "Running tool..."

            cancel_event.set()

            with patch("cleankoda.agent.LLMService.stream_completion", side_effect=mock_stream_llm):
                tokens = []
                sb = MagicMock()
                mock_tool = MagicMock()
                mock_tool.schema = [{"type": "function", "function": {"name": "custom_tool"}}]
                agent = Agent(
                    memory=mem,
                    tools=[mock_tool],
                    sandbox=sb,
                )
                async for token in agent.run(cancel_event=cancel_event):
                    tokens.append(token)

            self.assertIn("Agent execution cancelled.", "".join(tokens))

        asyncio.run(_test())

    def test_run_agent_status_callback_invocation(self):
        async def _test():
            mem = Memory(system_prompt="Test")
            statuses = []

            def status_cb(st: SessionState):
                statuses.append(st.get_combined_status())

            tool_chunk = {
                "id": "1",
                "object": "chat.completion.chunk",
                "created": 12345,
                "model": "gpt-4o",
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": 0,
                            "id": "call_123",
                            "type": "function",
                            "function": {"name": "list_files", "arguments": "{}"}
                        }]
                    },
                    "finish_reason": "tool_calls"
                }]
            }

            text_chunk = {
                "id": "2",
                "object": "chat.completion.chunk",
                "created": 12345,
                "model": "gpt-4o",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "Done."},
                    "finish_reason": "stop"
                }]
            }

            call_count = 0

            async def mock_stream_llm(messages, **kwargs):
                nonlocal call_count
                call_count += 1
                chunks_out = kwargs.get("chunks_out")
                if call_count == 1:
                    if chunks_out is not None:
                        chunks_out.append(tool_chunk)
                else:
                    if chunks_out is not None:
                        chunks_out.append(text_chunk)
                    yield "Done."

            mock_sandbox = MagicMock()
            mock_tool = MagicMock()
            mock_tool.schema = [{"type": "function", "function": {"name": "list_files"}}]
            mock_tool.execute = AsyncMock(return_value="file1.txt")

            get_session_state().subscribe(status_cb)
            with patch("cleankoda.agent.LLMService.stream_completion", side_effect=mock_stream_llm):
                tokens = []
                agent = Agent(
                    memory=mem,
                    tools=[mock_tool],
                    sandbox=mock_sandbox,
                )
                async for token in agent.run():
                    tokens.append(token)

                output = "".join(tokens)
                self.assertIn("list_files", output)
                self.assertIn("Done.", output)
                self.assertTrue(any("Execute tool: list_files" in s for s in statuses if s))

        asyncio.run(_test())

    def test_run_agent_records_streamed_usage_and_cost(self):
        async def _test():
            mem = Memory(system_prompt="Test")
            mem.add_user("Hello agent")

            async def mock_stream_llm(messages, **kwargs):
                chunks_out = kwargs.get("chunks_out")
                if chunks_out is not None:
                    chunks_out.append({
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "created": 12345,
                        "model": "gpt-4o",
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant", "content": "Hello user!"},
                            "finish_reason": "stop",
                        }],
                    })
                    chunks_out.append({
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "created": 12345,
                        "model": "gpt-4o",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 2307,
                            "completion_tokens": 19,
                            "total_tokens": 2326,
                        },
                    })
                yield "Hello user!"

            with patch("cleankoda.agent.LLMService.stream_completion", side_effect=mock_stream_llm), patch(
                "litellm.completion_cost", return_value=0.0042
            ):
                sb = Sandbox(default_image_id=None, workspace=Path.cwd())
                agent = Agent(memory=mem, tools=[], sandbox=sb)
                tokens = [token async for token in agent.run()]

            self.assertEqual("".join(tokens), "Hello user!")
            usage = mem.get_usage_summary()
            self.assertEqual(usage.requests, 1)
            self.assertEqual(usage.prompt_tokens, 2307)
            self.assertEqual(usage.completion_tokens, 19)
            self.assertEqual(usage.total_tokens, 2326)
            self.assertTrue(usage.has_known_cost)
            self.assertAlmostEqual(usage.total_cost_usd, 0.0042)
            self.assertEqual(usage.format_cost(), "$0.0042")
            self.assertIn("usage", mem.messages[-1])
            self.assertEqual(mem.messages[-1]["usage"]["prompt_tokens"], 2307)
            self.assertEqual(mem.messages[-1]["usage"]["completion_tokens"], 19)
            self.assertEqual(mem.messages[-1]["usage"]["total_tokens"], 2326)
            self.assertAlmostEqual(mem.messages[-1]["usage"]["cost_usd"], 0.0042)

        asyncio.run(_test())

    def test_run_agent_persists_usage_in_memory_json_for_tool_and_final_turns(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmpdir:
                file_path = Path(tmpdir) / "memory.json"
                mem = MemoryInFile(system_prompt="Test", file=file_path)
                mem.add_user("List files")

                tool_chunk = {
                    "id": "chatcmpl-tool",
                    "object": "chat.completion.chunk",
                    "created": 12345,
                    "model": "gpt-4o",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "list_files", "arguments": "{}"},
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }
                tool_usage_chunk = {
                    "id": "chatcmpl-tool",
                    "object": "chat.completion.chunk",
                    "created": 12345,
                    "model": "gpt-4o",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 25,
                        "total_tokens": 525,
                    },
                }
                final_chunk = {
                    "id": "chatcmpl-final",
                    "object": "chat.completion.chunk",
                    "created": 12346,
                    "model": "gpt-4o",
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": "All done."},
                        "finish_reason": "stop",
                    }],
                }
                final_usage_chunk = {
                    "id": "chatcmpl-final",
                    "object": "chat.completion.chunk",
                    "created": 12346,
                    "model": "gpt-4o",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 600,
                        "completion_tokens": 10,
                        "total_tokens": 610,
                    },
                }

                call_count = 0

                async def mock_stream_llm(messages, **kwargs):
                    nonlocal call_count
                    call_count += 1
                    # Ensure 'usage' metadata from earlier turns is never sent back to LLM
                    for m in messages:
                        if isinstance(m, dict):
                            self.assertNotIn("usage", m)
                    chunks_out = kwargs.get("chunks_out")
                    if call_count == 1:
                        if chunks_out is not None:
                            chunks_out.extend([tool_chunk, tool_usage_chunk])
                    else:
                        if chunks_out is not None:
                            chunks_out.extend([final_chunk, final_usage_chunk])
                        yield "All done."

                mock_sandbox = MagicMock()
                mock_tool = MagicMock()
                mock_tool.schema = [{"type": "function", "function": {"name": "list_files"}}]
                mock_tool.execute = AsyncMock(return_value="a.py")

                with patch("cleankoda.agent.LLMService.stream_completion", side_effect=mock_stream_llm), patch(
                    "litellm.completion_cost", side_effect=[0.001, 0.002]
                ):
                    agent = Agent(memory=mem, tools=[mock_tool], sandbox=mock_sandbox)
                    _ = [t async for t in agent.run()]

                persisted = json.loads(file_path.read_text(encoding="utf-8"))
                assistant_msgs = [m for m in persisted if m.get("role") == "assistant"]
                self.assertEqual(len(assistant_msgs), 2)
                self.assertEqual(assistant_msgs[0]["usage"]["total_tokens"], 525)
                self.assertAlmostEqual(assistant_msgs[0]["usage"]["cost_usd"], 0.001)
                self.assertEqual(assistant_msgs[1]["usage"]["total_tokens"], 610)
                self.assertAlmostEqual(assistant_msgs[1]["usage"]["cost_usd"], 0.002)

        asyncio.run(_test())


if __name__ == "__main__":
    unittest.main()
