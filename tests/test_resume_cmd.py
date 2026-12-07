import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from prompt_toolkit.document import Document
from prompt_toolkit.layout.containers import FloatContainer, Window

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.commands.cmd_resume import _show_tui_modal_resume_dialog
from cleankoda.memory import Memory, MemoryInFile
from cleankoda.sandbox import Sandbox
from cleankoda.state import AgentActivity, get_session_state, set_activity
from cleankoda.tui import SlashCommandCompleter, TUI


class TestResumeCommand(unittest.TestCase):

    def setUp(self) -> None:
        state = get_session_state()
        state.status_slots.clear()
        set_activity(AgentActivity.IDLE)

    def test_resume_command_registered_and_completable(self) -> None:
        cmd_names = {c.name for c in registry.list_commands()}
        self.assertIn("resume", cmd_names)

        completer = SlashCommandCompleter()
        completions = [c.text for c in completer.get_completions(Document("/res", 4), None)]
        self.assertIn("/resume", completions)

    def test_resume_requires_file_backed_memory(self) -> None:
        ctx = CommandContext(memory=Memory(system_prompt="System"))
        res = asyncio.run(registry.dispatch_async("/resume", ctx))
        self.assertIn("File-backed memory is required", res.output)

    def test_resume_no_archives_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / ".agents" / "memory.json"
            mem = MemoryInFile(system_prompt="System", file=file_path)
            ctx = CommandContext(memory=mem)

            res = asyncio.run(registry.dispatch_async("/resume", ctx))
            self.assertEqual(res.output, "No archived conversations found.")

    def test_resume_headless_lists_archives_and_resumes_by_index_and_substring(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            agents_dir = Path(tmpdir) / ".agents"
            conv_dir = agents_dir / "conversations"
            conv_dir.mkdir(parents=True, exist_ok=True)

            older = conv_dir / "20261128_fix-auth-bug.json"
            older.write_text(
                json.dumps([
                    {"role": "system", "content": "System"},
                    {"role": "user", "content": "Fix auth bug"},
                    {
                        "role": "assistant",
                        "content": "Auth fixed.",
                        "usage": {
                            "prompt_tokens": 500,
                            "completion_tokens": 20,
                            "total_tokens": 520,
                            "cached_tokens": 100,
                            "cost_usd": 0.0012,
                            "model": "openai/gpt-4o",
                        },
                    },
                ]),
                encoding="utf-8",
            )
            newer = conv_dir / "20261129_add-cost-command.json"
            newer.write_text(
                json.dumps([
                    {"role": "system", "content": "System"},
                    {"role": "user", "content": "Add cost command"},
                    {"role": "assistant", "content": "Added /cost."},
                ]),
                encoding="utf-8",
            )
            os.utime(older, (1000, 1000))
            os.utime(newer, (2000, 2000))

            mem = MemoryInFile(system_prompt="System", file=agents_dir / "memory.json")
            ctx = CommandContext(memory=mem)

            # Without args in headless mode -> numbered list sorted newest-first
            list_res = asyncio.run(registry.dispatch_async("/resume", ctx))
            self.assertIn("1. 20261129_add-cost-command.json (2 msgs)", list_res.output)
            self.assertIn("2. 20261128_fix-auth-bug.json (2 msgs, $0.0012)", list_res.output)

            # Resume by index (2 -> older conversation)
            res_idx = asyncio.run(registry.dispatch_async("/resume 2", ctx))
            self.assertIn("Resumed conversation: 20261128_fix-auth-bug.json", res_idx.output)
            self.assertEqual(mem.messages[-1]["content"], "Auth fixed.")
            self.assertEqual(mem.get_usage_summary().total_tokens, 520)

            # Resuming another conversation archives the active one first
            res_sub = asyncio.run(registry.dispatch_async("/resume add-cost", ctx))
            self.assertIn("Previous conversation archived to", res_sub.output)
            self.assertIn("Resumed conversation: 20261129_add-cost-command.json", res_sub.output)
            self.assertEqual(mem.messages[-1]["content"], "Added /cost.")

            # Active memory.json on disk matches resumed conversation
            persisted = json.loads((agents_dir / "memory.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted[-1]["content"], "Added /cost.")

    def test_resume_error_handling_for_invalid_query_and_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            agents_dir = Path(tmpdir) / ".agents"
            conv_dir = agents_dir / "conversations"
            conv_dir.mkdir(parents=True, exist_ok=True)

            bad_file = conv_dir / "20261129_corrupt.json"
            bad_file.write_text("{not valid json", encoding="utf-8")

            mem = MemoryInFile(system_prompt="System", file=agents_dir / "memory.json")
            mem.add_user("Active work")
            ctx = CommandContext(memory=mem)

            res_bad_idx = asyncio.run(registry.dispatch_async("/resume 99", ctx))
            self.assertIn("Invalid conversation index", res_bad_idx.output)

            res_missing = asyncio.run(registry.dispatch_async("/resume nonexistent", ctx))
            self.assertIn("Archived conversation not found", res_missing.output)

            res_corrupt = asyncio.run(registry.dispatch_async("/resume corrupt", ctx))
            self.assertIn("Failed to load conversation", res_corrupt.output)
            # Active memory must remain untouched
            self.assertEqual(mem.messages[-1]["content"], "Active work")

    def test_resume_updates_tui_conversation_area_and_status_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            agents_dir = Path(tmpdir) / ".agents"
            conv_dir = agents_dir / "conversations"
            conv_dir.mkdir(parents=True, exist_ok=True)

            archive_file = conv_dir / "20261130_refactor-parser.json"
            archive_file.write_text(
                json.dumps([
                    {"role": "system", "content": "System"},
                    {"role": "user", "content": "Refactor parser module"},
                    {
                        "role": "assistant",
                        "content": "Parser refactored cleanly.",
                        "usage": {
                            "prompt_tokens": 1200,
                            "completion_tokens": 80,
                            "total_tokens": 1280,
                            "cached_tokens": 400,
                            "cost_usd": 0.0033,
                            "model": "openai/gpt-4o",
                        },
                    },
                ]),
                encoding="utf-8",
            )

            mem = MemoryInFile(system_prompt="System", file=agents_dir / "memory.json")
            sb = Sandbox(default_image_id=None, workspace=Path(tmpdir))
            agent = Agent(memory=mem, tools=[], sandbox=sb)
            tui = TUI(agent)

            ctx = CommandContext(memory=mem, app=tui.app, agent=agent)
            res = asyncio.run(registry.dispatch_async("/resume refactor-parser", ctx))

            self.assertIn("Resumed conversation: 20261130_refactor-parser.json", res.output)
            self.assertIn("> Refactor parser module", tui.conversation_area.text)
            self.assertIn("  Parser refactored cleanly.", tui.conversation_area.text)
            self.assertIn("Tokens: [1,280 (400 cached)] | Cost: [$0.0033]", tui.status_line.text)

    def test_tui_modal_resume_dialog_select_and_cancel(self) -> None:
        async def _test() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                f1 = Path(tmpdir) / "20261130_first.json"
                f1.write_text(
                    json.dumps([{"role": "user", "content": "First"}]),
                    encoding="utf-8",
                )
                mock_app = MagicMock()
                mock_app.layout.current_window = MagicMock()
                float_container = FloatContainer(content=Window(), floats=[])

                # Confirm with Enter (binding index 1)
                task = asyncio.create_task(
                    _show_tui_modal_resume_dialog(mock_app, float_container, [f1])
                )
                await asyncio.sleep(0.01)
                self.assertEqual(len(float_container.floats), 1)
                dialog_kb = float_container.floats[0].content.key_bindings
                dialog_kb.bindings[1].handler(None)
                selected = await task
                self.assertEqual(selected, f1)
                self.assertEqual(len(float_container.floats), 0)

                # Cancel with Escape (binding index 0)
                task_cancel = asyncio.create_task(
                    _show_tui_modal_resume_dialog(mock_app, float_container, [f1])
                )
                await asyncio.sleep(0.01)
                dialog_kb = float_container.floats[0].content.key_bindings
                dialog_kb.bindings[0].handler(None)
                cancelled = await task_cancel
                self.assertIsNone(cancelled)
                self.assertEqual(len(float_container.floats), 0)

        asyncio.run(_test())


if __name__ == "__main__":
    unittest.main()
