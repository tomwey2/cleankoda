from datetime import datetime
import json
import tempfile
import unittest
from pathlib import Path

from cleankoda.commands import CommandContext, registry
from cleankoda.memory import Memory, MemoryInFile


class TestCommandRegistry(unittest.TestCase):

    def test_auto_loaded_commands_present(self):
        cmds = registry.list_commands()
        cmd_names = {c.name for c in cmds}
        self.assertIn("exit", cmd_names)
        self.assertIn("clear", cmd_names)
        self.assertIn("cost", cmd_names)
        self.assertIn("model", cmd_names)
        self.assertIn("help", cmd_names)

    def test_cmd_exit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            memory = MemoryInFile(system_prompt="Test System Prompt", file=file_path)
            ctx = CommandContext(memory=memory)

            res = registry.dispatch("/exit", ctx)
            self.assertTrue(res.should_exit)
            self.assertEqual(res.output, "Goodbye!")

            # Test alias
            res_alias = registry.dispatch("/q", ctx)
            self.assertTrue(res_alias.should_exit)

    def test_cmd_clear(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            agents_dir = Path(tmpdir) / ".agents"
            file_path = agents_dir / "memory.json"
            memory = MemoryInFile(system_prompt="Test System Prompt", file=file_path)
            ctx = CommandContext(memory=memory)

            memory.add_user("Fix login timeout bug")
            memory.add_assistant("Fixed it.")
            self.assertEqual(len(memory.messages), 3)  # system + user + assistant

            res = registry.dispatch("/clear", ctx)
            today = datetime.now().strftime("%Y%m%d")
            expected_archive = agents_dir / "conversations" / f"{today}_fix-login-timeout-bug.json"

            self.assertTrue(expected_archive.is_file())
            archived = json.loads(expected_archive.read_text(encoding="utf-8"))
            self.assertEqual(len(archived), 3)
            self.assertEqual(archived[1]["content"], "Fix login timeout bug")

            self.assertIn("Conversation memory cleared.", res.output)
            self.assertIn(expected_archive.name, res.output)
            self.assertEqual(len(memory.messages), 1)  # only system remains

            # Running /clear again on empty conversation does not create a new archive
            res_second = registry.dispatch("/clear", ctx)
            self.assertEqual(res_second.output, "Conversation memory cleared.")
            self.assertEqual(len(list((agents_dir / "conversations").glob("*.json"))), 1)

    def test_cmd_help(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            memory = MemoryInFile(system_prompt="Test System Prompt", file=file_path)
            ctx = CommandContext(memory=memory)

            res = registry.dispatch("/help", ctx)
            self.assertIn("Available Commands:", res.output)
            self.assertIn("/exit", res.output)
            self.assertIn("/clear", res.output)
            self.assertIn("/model", res.output)

    def test_unknown_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            memory = MemoryInFile(system_prompt="Test System Prompt", file=file_path)
            ctx = CommandContext(memory=memory)

            res = registry.dispatch("/foobar", ctx)
            self.assertIn("Unknown command: '/foobar'", res.output)

    def test_cmd_cost_from_memory_and_clear_resets(self):
        memory = Memory(system_prompt="Test")
        ctx = CommandContext(memory=memory)

        memory.add_user("Hello")
        memory.add_assistant(
            "Hi!",
            usage={
                "prompt_tokens": 2307,
                "completion_tokens": 19,
                "total_tokens": 2326,
                "cached_tokens": 1500,
                "cost_usd": 0.0042,
                "model": "openai/gpt-4o",
            },
        )

        res = registry.dispatch("/cost", ctx)
        self.assertIn("2,307", res.output)
        self.assertIn("1,500", res.output)
        self.assertIn("19", res.output)
        self.assertIn("2,326", res.output)
        self.assertIn("$0.0042", res.output)
        self.assertIn("openai/gpt-4o", res.output)

        clear_res = registry.dispatch("/clear", ctx)
        self.assertEqual(clear_res.output, "Conversation memory cleared.")

        after_res = registry.dispatch("/cost", ctx)
        self.assertIn("Requests:          0", after_res.output)
        self.assertIn("$0.0000", after_res.output)


if __name__ == "__main__":
    unittest.main()
