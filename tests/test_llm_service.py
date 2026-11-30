import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
)

from cleankoda.agent import Agent
from cleankoda.config import AppConfig, config
from cleankoda.llm import LLMService
from cleankoda.memory import MemoryInFile


class TestLLMService(unittest.TestCase):

    def test_stream_llm_completion_success(self):
        async def _test():
            messages = [{"role": "user", "content": "Hello"}]

            mock_chunk1 = {"choices": [{"delta": {"content": "Hello"}}]}
            mock_chunk2 = {"choices": [{"delta": {"content": " world!"}}]}

            async def mock_acompletion(*args, **kwargs):
                self.assertEqual(kwargs.get("model"), "openai/gpt-4o")
                self.assertEqual(kwargs.get("api_key"), "test-key")
                self.assertTrue(kwargs.get("stream"))
                self.assertEqual(kwargs.get("stream_options"), {"include_usage": True})
                for chunk in [mock_chunk1, mock_chunk2]:
                    yield chunk

            with patch("litellm.acompletion", side_effect=mock_acompletion), patch.object(
                config, "provider", "openai"
            ), patch.object(config, "model", "gpt-4o"), patch.object(
                AppConfig, "get_active_api_key", return_value="test-key"
            ):
                chunks = []
                async for token in LLMService().stream_completion(messages, tools=[]):
                    chunks.append(token)

                self.assertEqual("".join(chunks), "Hello world!")

        asyncio.run(_test())

    def test_stream_llm_completion_ollama_no_api_key(self):
        async def _test():
            messages = [{"role": "user", "content": "Hello"}]

            async def mock_acompletion(*args, **kwargs):
                self.assertEqual(kwargs.get("api_key"), "dummy")
                self.assertEqual(kwargs.get("api_base"), "http://localhost:11434/v1")
                self.assertEqual(kwargs.get("model"), "ollama/llama3.3")
                mock_chunk = {"choices": [{"delta": {"content": "Ollama response"}}]}
                yield mock_chunk

            with patch("litellm.acompletion", side_effect=mock_acompletion), patch.object(
                config, "provider", "ollama"
            ), patch.object(config, "model", "llama3.3"):
                chunks = []
                async for token in LLMService().stream_completion(messages, tools=[]):
                    chunks.append(token)

                self.assertEqual("".join(chunks), "Ollama response")

        asyncio.run(_test())

    def test_stream_llm_completion_auth_error(self):
        async def _test():
            messages = [{"role": "user", "content": "Hello"}]

            auth_err = AuthenticationError(
                message="Invalid API Key",
                response=MagicMock(status_code=401),
                llm_provider="anthropic",
                model="claude-3-5-sonnet-latest",
            )

            with patch("litellm.acompletion", side_effect=auth_err), patch.object(
                config, "provider", "anthropic"
            ), patch.object(config, "model", "claude-3-5-sonnet-latest"):
                chunks = []
                async for token in LLMService().stream_completion(messages, tools=[]):
                    chunks.append(token)

                result = "".join(chunks)
                self.assertIn("Authentication Error", result)

        asyncio.run(_test())

    def test_run_agent_tool_execution(self):
        async def _test():
            with tempfile.TemporaryDirectory() as tmpdir:
                file_path = Path(tmpdir) / "memory.json"
                mem = MemoryInFile(system_prompt="Test", file=file_path)
                mem.add_user("List files")

            chunk_tool_1 = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 1234,
                "model": "gpt-4o",
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": 0,
                            "id": "call_test123",
                            "type": "function",
                            "function": {"name": "list_files", "arguments": '{"path": "."}'}
                        }]
                    },
                    "finish_reason": "tool_calls"
                }]
            }

            chunk_text_2 = {
                "id": "chatcmpl-2",
                "object": "chat.completion.chunk",
                "created": 1235,
                "model": "gpt-4o",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "Done listing files."},
                    "finish_reason": "stop"
                }]
            }

            call_count = 0

            async def mock_acompletion(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                self.assertIn("tools", kwargs)
                if call_count == 1:
                    yield chunk_tool_1
                else:
                    yield chunk_text_2

            mock_sandbox = MagicMock()
            mock_tool = MagicMock()
            mock_tool.schema = [{
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List files",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }]
            mock_tool.execute = AsyncMock(return_value="file1.txt\nfile2.txt")

            with patch("litellm.acompletion", side_effect=mock_acompletion):
                chunks = []
                agent = Agent(memory=mem, tools=[mock_tool], sandbox=mock_sandbox)
                async for token in agent.run():
                    chunks.append(token)

                output = "".join(chunks)
                self.assertIn("list_files(.)", output)
                self.assertNotIn("Tool Output", output)
                self.assertIn("Done listing files.", output)
                mock_tool.execute.assert_called_once_with(path=".")
                self.assertEqual(call_count, 2)

        asyncio.run(_test())

    def test_llm_service_class_instance_methods(self):
        service = LLMService()
        self.assertEqual(service.format_tool_call_display("read_file", '{"path": "test.py"}'), "read_file(test.py)")
        err = APIConnectionError(message="OpenAIException - Loading model", llm_provider="custom", model="qwen")
        self.assertTrue(service.is_cold_start_error(err))

    def test_stream_completion_preserves_usage_only_chunk(self):
        async def _test():
            messages = [{"role": "user", "content": "Hello"}]
            content_chunk = {
                "id": "chatcmpl-u1",
                "object": "chat.completion.chunk",
                "created": 1234,
                "model": "gpt-4o",
                "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}],
            }
            usage_only_chunk = {
                "id": "chatcmpl-u1",
                "object": "chat.completion.chunk",
                "created": 1234,
                "model": "gpt-4o",
                "choices": [],
                "usage": {
                    "prompt_tokens": 2307,
                    "completion_tokens": 19,
                    "total_tokens": 2326,
                },
            }

            async def mock_acompletion(*args, **kwargs):
                self.assertEqual(kwargs.get("stream_options"), {"include_usage": True})
                yield content_chunk
                yield usage_only_chunk

            with patch("litellm.acompletion", side_effect=mock_acompletion), patch.object(
                config, "provider", "openai"
            ), patch.object(config, "model", "gpt-4o"), patch.object(
                AppConfig, "get_active_api_key", return_value="test-key"
            ):
                chunks_out = []
                tokens = []
                async for token in LLMService().stream_completion(
                    messages, tools=[], chunks_out=chunks_out
                ):
                    tokens.append(token)

                self.assertEqual("".join(tokens), "Hi")
                self.assertEqual(len(chunks_out), 2)
                self.assertEqual(chunks_out[-1]["choices"], [])
                self.assertEqual(chunks_out[-1]["usage"]["total_tokens"], 2326)

        asyncio.run(_test())

    def test_extract_usage_and_cost(self):
        service = LLMService()
        mock_response = MagicMock()
        mock_response.model = "gpt-4o"
        mock_response.usage = MagicMock(
            prompt_tokens=2307,
            completion_tokens=19,
            total_tokens=2326,
            prompt_tokens_details=MagicMock(cached_tokens=1500),
            cache_read_input_tokens=None,
        )
        mock_response._hidden_params = {}

        with patch("litellm.completion_cost", return_value=0.00595) as mock_cost:
            record = service.extract_usage_and_cost(mock_response, model="openai/gpt-4o")
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.prompt_tokens, 2307)
            self.assertEqual(record.completion_tokens, 19)
            self.assertEqual(record.total_tokens, 2326)
            self.assertEqual(record.cached_tokens, 1500)
            self.assertAlmostEqual(record.cost_usd or 0.0, 0.00595)
            self.assertEqual(record.model, "openai/gpt-4o")
            mock_cost.assert_called_once_with(
                completion_response=mock_response, model="openai/gpt-4o"
            )

    def test_extract_usage_and_cost_anthropic_cache_read_fallback(self):
        service = LLMService()
        mock_response = MagicMock()
        mock_response.model = "claude-3-5-sonnet-latest"
        mock_response.usage = MagicMock(
            prompt_tokens=1200,
            completion_tokens=50,
            total_tokens=1250,
            prompt_tokens_details=None,
            cache_read_input_tokens=800,
        )
        mock_response._hidden_params = {"response_cost": 0.0021}

        record = service.extract_usage_and_cost(
            mock_response, model="anthropic/claude-3-5-sonnet-latest"
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.cached_tokens, 800)
        self.assertAlmostEqual(record.cost_usd or 0.0, 0.0021)

    def test_extract_usage_and_cost_unknown_model_returns_none_cost(self):
        service = LLMService()
        mock_response = MagicMock()
        mock_response.model = "custom-local-model"
        mock_response.usage = MagicMock(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            prompt_tokens_details=None,
            cache_read_input_tokens=None,
        )
        mock_response._hidden_params = {}

        with patch("litellm.completion_cost", side_effect=ValueError("Unmapped model")):
            record = service.extract_usage_and_cost(mock_response, model="ollama/custom-local-model")
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.total_tokens, 120)
            self.assertIsNone(record.cost_usd)

    def test_stream_completion_strips_usage_metadata_from_outgoing_messages(self):
        async def _test():
            messages = [
                {"role": "user", "content": "First"},
                {
                    "role": "assistant",
                    "content": "Reply",
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 10,
                        "total_tokens": 110,
                        "cost_usd": 0.001,
                        "model": "openai/gpt-4o",
                    },
                },
                {"role": "user", "content": "Second"},
            ]

            async def mock_acompletion(*args, **kwargs):
                sent_messages = kwargs.get("messages")
                self.assertEqual(len(sent_messages), 3)
                self.assertNotIn("usage", sent_messages[1])
                yield {"choices": [{"delta": {"content": "OK"}}]}

            with patch("litellm.acompletion", side_effect=mock_acompletion), patch.object(
                config, "provider", "openai"
            ), patch.object(config, "model", "gpt-4o"), patch.object(
                AppConfig, "get_active_api_key", return_value="test-key"
            ):
                tokens = [t async for t in LLMService().stream_completion(messages, tools=[])]
                self.assertEqual("".join(tokens), "OK")
                # Original message in memory must remain untouched
                self.assertIn("usage", messages[1])

        asyncio.run(_test())


if __name__ == "__main__":
    unittest.main()
