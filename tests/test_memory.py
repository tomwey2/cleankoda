from cleankoda.memory import MemoryInFile
import json
import tempfile
import unittest
from pathlib import Path
from cleankoda.memory import Memory


class TestMemory(unittest.TestCase):

    def test_init_without_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            mem = MemoryInFile(system_prompt="Test System Prompt", file=file_path)
            self.assertEqual(len(mem), 1)
            self.assertEqual(mem[0], {"role": "system", "content": "Test System Prompt"})
            self.assertTrue(file_path.exists())

    def test_init_with_existing_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            saved_messages = [
                {"role": "system", "content": "Saved System Prompt"},
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there!"},
            ]
            file_path.write_text(json.dumps(saved_messages), encoding="utf-8")

            mem = MemoryInFile(system_prompt="New System Prompt", file=file_path)
            self.assertEqual(len(mem), 3)
            self.assertEqual(mem.messages, saved_messages)

    def test_init_with_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            file_path.write_text("invalid json content", encoding="utf-8")

            mem = MemoryInFile(system_prompt="Fallback Prompt", file=file_path)
            self.assertEqual(len(mem), 1)
            self.assertEqual(mem[0]["content"], "Fallback Prompt")

    def test_load_memory_explicit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            mem = MemoryInFile(system_prompt="Initial", file=file_path)
            self.assertEqual(len(mem), 1)

            saved_messages = [
                {"role": "system", "content": "System"},
                {"role": "user", "content": "User message"},
            ]
            file_path.write_text(json.dumps(saved_messages), encoding="utf-8")

            loaded = mem.load_memory()
            self.assertTrue(loaded)
            self.assertEqual(len(mem), 2)
            self.assertEqual(mem.messages, saved_messages)

    def test_add_assistant_persists_usage_to_memory_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            mem = MemoryInFile(system_prompt="System", file=file_path)
            mem.add_user("Hi")
            usage = {
                "prompt_tokens": 2307,
                "completion_tokens": 19,
                "total_tokens": 2326,
                "cost_usd": 0.0042,
                "model": "openai/gpt-4o",
            }
            mem.add_assistant("Hello!", usage=usage)

            self.assertEqual(mem.messages[-1]["usage"], usage)

            persisted = json.loads(file_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted[-1]["role"], "assistant")
            self.assertEqual(persisted[-1]["content"], "Hello!")
            self.assertEqual(persisted[-1]["usage"], usage)

    def test_usage_summary_persists_across_reload_and_resets_on_clear(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            mem = MemoryInFile(system_prompt="System", file=file_path)
            self.assertEqual(mem.get_usage_summary().total_tokens, 0)
            self.assertEqual(mem.get_usage_summary().format_cost(), "$0.0000")

            mem.add_user("First")
            mem.add_assistant(
                "Local reply",
                usage={
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "cost_usd": None,
                    "model": "ollama/llama3.3",
                },
            )
            self.assertEqual(mem.get_usage_summary().format_cost(), "n/a")

            mem.add_user("Second")
            mem.add_assistant(
                "Cloud reply",
                usage={
                    "prompt_tokens": 2307,
                    "completion_tokens": 19,
                    "total_tokens": 2326,
                    "cached_tokens": 1500,
                    "cost_usd": 0.0042,
                    "model": "openai/gpt-4o",
                },
            )

            # Simulate restarting cleankoda by loading a fresh MemoryInFile from disk
            reloaded = MemoryInFile(system_prompt="System", file=file_path)
            summary = reloaded.get_usage_summary()
            self.assertEqual(summary.requests, 2)
            self.assertEqual(summary.prompt_tokens, 2407)
            self.assertEqual(summary.completion_tokens, 39)
            self.assertEqual(summary.total_tokens, 2446)
            self.assertEqual(summary.cached_tokens, 1500)
            self.assertTrue(summary.has_known_cost)
            self.assertAlmostEqual(summary.total_cost_usd, 0.0042)
            self.assertEqual(summary.format_cost(), "$0.0042")
            self.assertIsNotNone(summary.last_usage)
            assert summary.last_usage is not None
            self.assertEqual(summary.last_usage.model, "openai/gpt-4o")
            self.assertEqual(summary.last_usage.cached_tokens, 1500)

            # Clearing conversation resets usage and cost back to 0
            reloaded.clear(keep_system=True)
            cleared_summary = reloaded.get_usage_summary()
            self.assertEqual(cleared_summary.requests, 0)
            self.assertEqual(cleared_summary.total_tokens, 0)
            self.assertEqual(cleared_summary.cached_tokens, 0)
            self.assertEqual(cleared_summary.format_cost(), "$0.0000")


if __name__ == "__main__":
    unittest.main()
