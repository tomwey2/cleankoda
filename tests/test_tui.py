import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from prompt_toolkit.buffer import CompletionState
from prompt_toolkit.completion import Completion
from prompt_toolkit.document import Document

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.memory import Memory, MemoryInFile
from cleankoda.sandbox import Sandbox, UnavailableEnvironment
from cleankoda.state import clear_status, get_session_state, set_status
from cleankoda.tools import Bash, ListDir, ReadFile, WriteFile
from cleankoda.tui import ChatLexer, SlashCommandCompleter, TUI, TUI_STYLE


class TestSlashCommandCompleter(unittest.TestCase):

    def setUp(self):
        self.completer = SlashCommandCompleter()

    def test_trigger_on_slash(self):
        doc = Document("/", 1)
        completions = list(self.completer.get_completions(doc, None))
        texts = [c.text for c in completions]
        self.assertIn("/plan", texts)
        self.assertIn("/provider", texts)
        self.assertIn("/model", texts)
        self.assertIn("/clear", texts)
        self.assertIn("/help", texts)
        self.assertIn("/exit", texts)
        for c in completions:
            self.assertEqual(c.start_position, -1)

    def test_prefix_filtering_case_insensitive(self):
        doc = Document("/PROV", 5)
        completions = list(self.completer.get_completions(doc, None))
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0].text, "/provider")
        self.assertEqual(completions[0].display_meta_text, registry._commands["provider"].description)
        self.assertEqual(completions[0].start_position, -5)

    def test_no_completion_without_slash(self):
        doc = Document("hello world", 11)
        completions = list(self.completer.get_completions(doc, None))
        self.assertEqual(len(completions), 0)

    def test_no_completion_after_trailing_space(self):
        doc = Document("/exit ", 6)
        completions = list(self.completer.get_completions(doc, None))
        self.assertEqual(len(completions), 0)


class TestChatLexer(unittest.TestCase):

    def test_rich_color_tags(self):
        doc = Document("[yellow]LLM startup aborted.[/yellow]\n[green]✔ Model ready.[/green]", 0)
        lexer = ChatLexer()
        get_line = lexer.lex_document(doc)

        line0 = get_line(0)
        self.assertEqual(line0, [("fg:ansiyellow", "LLM startup aborted.")])

        line1 = get_line(1)
        self.assertEqual(line1, [("fg:ansigreen", "✔ Model ready.")])

    def test_markdown_inline(self):
        doc = Document("Hello **bold** and *italic* and `code` and [link](http://test)", 0)
        lexer = ChatLexer()
        get_line = lexer.lex_document(doc)

        line0 = get_line(0)
        styles_and_texts = [(style, text) for style, text in line0]
        self.assertEqual(
            styles_and_texts,
            [
                ("", "Hello "),
                ("bold", "bold"),
                ("", " and "),
                ("italic", "italic"),
                ("", " and "),
                ("fg:ansicyan", "code"),
                ("", " and "),
                ("underline fg:ansiblue", "link"),
            ],
        )

    def test_headers_and_code_blocks(self):
        doc = Document("# Header 1\n```python\nprint('hello')\n```", 0)
        lexer = ChatLexer()
        get_line = lexer.lex_document(doc)

        self.assertEqual(get_line(0), [("bold fg:ansiyellow", "# Header 1")])
        self.assertEqual(get_line(1), [("bold fg:ansicyan", "```python")])
        self.assertEqual(get_line(2), [("fg:ansicyan", "print('hello')")])
        self.assertEqual(get_line(3), [("bold fg:ansicyan", "```")])


class TestTUIStyleAndConfig(unittest.TestCase):

    def test_tui_style_keys(self):
        self.assertTrue(len(TUI_STYLE.style_rules) > 0)


class TestTUIEscapeKeybinding(unittest.TestCase):

    def test_escape_clears_slash_command_prompt(self):
        memory = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        tools = [
            ListDir(sandbox=sb),
            ReadFile(sandbox=sb),
            WriteFile(sandbox=sb),
            Bash(sandbox=sb),
        ]
        agent = Agent(memory=memory, tools=tools, sandbox=sb)
        tui = TUI(agent)
        tui.input_field.text = "/model"

        # Trigger escape keybinding handler
        escape_binding = next(b for b in tui.kb.bindings if b.keys[0].value == "escape" or b.keys[0] == "escape")
        escape_binding.handler(MagicMock())
        self.assertEqual(tui.input_field.text, "")

    def test_escape_preserves_regular_prompt(self):
        memory = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        tools = [
            ListDir(sandbox=sb),
            ReadFile(sandbox=sb),
            WriteFile(sandbox=sb),
            Bash(sandbox=sb),
        ]
        agent = Agent(memory=memory, tools=tools, sandbox=sb)
        tui = TUI(agent)
        tui.input_field.text = "Hello world"

        # Trigger escape keybinding handler
        escape_binding = next(b for b in tui.kb.bindings if b.keys[0].value == "escape" or b.keys[0] == "escape")
        escape_binding.handler(MagicMock())
        self.assertEqual(tui.input_field.text, "Hello world")


class TestTUIEnterCompletionKeybinding(unittest.TestCase):

    @patch("prompt_toolkit.buffer.get_app")
    def test_enter_applies_completion_without_executing(self, mock_get_app):
        mock_app = MagicMock()
        def _close_coro(coro):
            if hasattr(coro, "close"):
                coro.close()
        mock_app.create_background_task.side_effect = _close_coro
        mock_get_app.return_value = mock_app

        memory = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        tools = [
            ListDir(sandbox=sb),
            ReadFile(sandbox=sb),
            WriteFile(sandbox=sb),
            Bash(sandbox=sb),
        ]
        agent = Agent(memory=memory, tools=tools, sandbox=sb)
        tui = TUI(agent)
        tui.input_field.text = "/m"
        tui.input_field.buffer.cursor_position = 2

        comp = Completion("/model", start_position=-2, display="/model")
        state = CompletionState(original_document=tui.input_field.buffer.document, completions=[comp])
        tui.input_field.buffer.complete_state = state

        # Find the enter keybinding registered for completions
        enter_binding = next(b for b in tui.kb.bindings if any(getattr(k, "value", k) in ("c-m", "enter") for k in b.keys))
        mock_event = MagicMock()
        mock_event.current_buffer = tui.input_field.buffer
        enter_binding.handler(mock_event)

        # Verify prompt text is updated to "/model" and complete_state is None
        self.assertEqual(tui.input_field.text, "/model")
        self.assertIsNone(tui.input_field.buffer.complete_state)


class TestTUIStatusManager(unittest.TestCase):

    def setUp(self):
        state = get_session_state()
        state.status_slots.clear()

    def test_status_manager_updates_status_line(self):
        memory = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        tools = [
            ListDir(sandbox=sb),
            ReadFile(sandbox=sb),
            WriteFile(sandbox=sb),
            Bash(sandbox=sb),
        ]
        agent = Agent(memory=memory, tools=tools, sandbox=sb)
        tui = TUI(agent)
        mock_app = MagicMock()
        tui.app = mock_app

        # Initially default status line text
        self.assertIn("[No active Issue]", tui.status_line.text)

        # Setting status via set_status automatically updates status line via reactive observer
        set_status("sandbox", "Sandbox: Startet (docker:latest)...")
        self.assertIn("Sandbox: Startet (docker:latest)...", tui.status_line.text)
        mock_app.invalidate.assert_called()

        # Multiple slots are combined
        set_status("llm", "LLM Cold Start: Versuch 1/10 (10s gewartet)")
        self.assertIn(
            "Sandbox: Startet (docker:latest)... | LLM Cold Start: Versuch 1/10 (10s gewartet)",
            tui.status_line.text,
        )

        # Clearing slots reverts back to active issue status when empty
        clear_status("sandbox")
        clear_status("llm")
        self.assertIn("[No active Issue]", tui.status_line.text)

        # Status line 1 reads tokens & cost directly from Memory
        self.assertIn("Tokens: [0] | Cost: [$0.0000]", tui.status_line.text)
        memory.add_assistant(
            "Reply",
            usage={
                "prompt_tokens": 2307,
                "completion_tokens": 19,
                "total_tokens": 2326,
                "cost_usd": 0.0042,
                "model": "openai/gpt-4o",
            },
        )
        get_session_state().notify()
        self.assertIn("Tokens: [2,326] | Cost: [$0.0042]", tui.status_line.text)

        # /clear resets memory and immediately brings status line back to 0
        registry.dispatch("/clear", CommandContext(memory=memory, agent=agent))
        self.assertIn("Tokens: [0] | Cost: [$0.0000]", tui.status_line.text)

    def test_status_line_restores_usage_from_persisted_memory_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "memory.json"
            file_path.write_text(
                json.dumps([
                    {"role": "system", "content": "Test"},
                    {"role": "user", "content": "Hello"},
                    {
                        "role": "assistant",
                        "content": "Hi",
                        "usage": {
                            "prompt_tokens": 1000,
                            "completion_tokens": 50,
                            "total_tokens": 1050,
                            "cached_tokens": 600,
                            "cost_usd": 0.0025,
                            "model": "openai/gpt-4o",
                        },
                    },
                ]),
                encoding="utf-8",
            )
            memory = MemoryInFile(system_prompt="Test", file=file_path)
            sb = Sandbox(default_image_id=None, workspace=Path.cwd())
            agent = Agent(memory=memory, tools=[], sandbox=sb)
            tui = TUI(agent)

            self.assertIn("Tokens: [1,050 (600 cached)] | Cost: [$0.0025]", tui.status_line.text)

    def test_conversation_area_renders_persisted_memory_and_clears_on_clear(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / ".agents" / "memory.json"
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(
                json.dumps([
                    {"role": "system", "content": "SECRET_SYSTEM_PROMPT"},
                    {"role": "user", "content": "Inspect agent.py"},
                    {
                        "role": "assistant",
                        "content": "Checking file now.",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"path": "src/cleankoda/agent.py"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "RAW_TOOL_FILE_CONTENTS_SHOULD_NOT_APPEAR",
                    },
                    {
                        "role": "assistant",
                        "content": "Everything looks clean.",
                    },
                ]),
                encoding="utf-8",
            )
            memory = MemoryInFile(system_prompt="SECRET_SYSTEM_PROMPT", file=file_path)
            sb = Sandbox(default_image_id=None, workspace=Path.cwd())
            agent = Agent(memory=memory, tools=[], sandbox=sb)
            tui = TUI(agent)

            # Startup renders user prompts, assistant text, and compact tool calls
            self.assertIn("> Inspect agent.py", tui.conversation_area.text)
            self.assertIn("  Checking file now.", tui.conversation_area.text)
            self.assertIn("  read_file(src/cleankoda/agent.py)", tui.conversation_area.text)
            self.assertIn("  Everything looks clean.", tui.conversation_area.text)
            # System prompt and raw tool output are hidden
            self.assertNotIn("SECRET_SYSTEM_PROMPT", tui.conversation_area.text)
            self.assertNotIn("RAW_TOOL_FILE_CONTENTS_SHOULD_NOT_APPEAR", tui.conversation_area.text)

            # /clear archives memory and resets conversation_area back to the banner
            registry.dispatch("/clear", CommandContext(memory=memory, app=tui.app, agent=agent))
            self.assertNotIn("> Inspect agent.py", tui.conversation_area.text)
            self.assertNotIn("Everything looks clean.", tui.conversation_area.text)
            self.assertIn("cleankoda v", tui.conversation_area.text)


class TestTUIIsolationStatus(unittest.TestCase):

    def test_status_line_displays_dev_only_and_fail_closed_states(self):
        memory = Memory(system_prompt="Test")
        sb = Sandbox(default_image_id=None, workspace=Path.cwd())
        agent = Agent(memory=memory, tools=[], sandbox=sb)
        tui = TUI(agent)

        self.assertIn("DEV-ONLY PROCESS", tui._get_status_line_1())

        sb.current_env = UnavailableEnvironment(Path.cwd(), reason="Docker offline")
        self.assertIn("UNAVAILABLE (fail-closed)", tui._get_status_line_1())


if __name__ == "__main__":
    unittest.main()
