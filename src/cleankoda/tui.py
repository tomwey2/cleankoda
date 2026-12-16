import asyncio
import re

from prompt_toolkit.application import Application
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition, completion_is_selected, has_completions
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import Float, FloatContainer, HSplit
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame, TextArea

from cleankoda.agent import Agent
from cleankoda.commands import CommandContext, registry
from cleankoda.config import config, get_version
from cleankoda.shared.events import AgentEvent, AgentEventType
from cleankoda.shared.models import IsolationLevel
from cleankoda.state import (
    AgentActivity,
    SessionState,
    clear_status,
    get_activity,
    get_active_issue,
    get_session_state,
    set_activity,
    set_status,
    get_allowed_commands,
)

BANNER = """
  ▄▄▄ █  ▄▄▄   ▄▄▄  ▄▄▄▄  █  ▄  ▄▄▄  ▄▄▄█  ▄▄▄
 █    █ █▄▄▄█  ▄▄▄█ █   █ █▄▀  █   █ █  █  ▄▄▄█
 ▀▄▄▄ █ ▀▄▄▄▄ ▀▄▄▄█ █   █ █ ▀▄ ▀▄▄▄▀ █▄▄█ ▀▄▄▄█
"""

TUI_STYLE = Style.from_dict({
    "completion-menu": "bg:#d0d0d0 #000000",
    "completion-menu.completion": "bg:#d0d0d0 #000000",
    "completion-menu.completion.current": "bg:#005f87 #ffffff noreverse bold",
    "completion-menu.meta": "bg:#d0d0d0 #555555",
    "completion-menu.meta.completion": "bg:#d0d0d0 #555555",
    "completion-menu.meta.completion.current": "bg:#005f87 #ffffff noreverse",
    "completion-menu.completion.current.meta": "bg:#005f87 #ffffff noreverse",
    "selected": "reverse bg:#264f78",  # Hervorhebung für markierten Text
})


class SlashCommandCompleter(Completer):
    """Autocompleter for slash commands in the TUI input line."""

    def __init__(self, commands: dict[str, str] | None = None) -> None:
        self._commands = commands

    def _get_commands(self) -> dict[str, str]:
        if self._commands is not None:
            return self._commands
        return {f"/{cmd.name}": cmd.description for cmd in registry.list_commands()}

    def get_completions(self, document, complete_event):
        text_before_cursor = document.text_before_cursor
        allowed = get_allowed_commands()

        # 1. Sub-Commands (z.B. /sandbox off) nur anbieten, wenn das Kommando erlaubt ist
        if text_before_cursor.startswith("/sandbox "):
            if "/sandbox" not in allowed:
                return
            parts = text_before_cursor.split()
            word = (
                parts[-1]
                if len(parts) > 1 and not text_before_cursor.endswith(" ")
                else ""
            )
            word_lower = word.lower()
            if "off".startswith(word_lower):
                yield Completion(
                    text="off",
                    start_position=-len(word),
                    display="off",
                    display_meta="Disable container sandbox (PROCESS_DEV_ONLY)",
                )
            if "inspect".startswith(word_lower):
                yield Completion(
                    text="inspect",
                    start_position=-len(word),
                    display="inspect",
                    display_meta="Inspect sandbox isolation boundaries via sys.inspect",
                )
            if "pool".startswith(word_lower):
                yield Completion(
                    text="pool",
                    start_position=-len(word),
                    display="pool",
                    display_meta="Show sandbox warm pool & TTL reaper telemetry",
                )
            return

        # 2. Wort vor dem Cursor ermitteln
        if text_before_cursor.endswith((" ", "\t", "\n")):
            word = ""
        else:
            words = text_before_cursor.split()
            word = words[-1] if words else text_before_cursor

        if not word.startswith("/"):
            return

        # 3. Befehle filtern: Prefix-Match UND im aktuellen State erlaubt
        commands_map = self._get_commands()
        word_lower = word.lower()

        for cmd, desc in commands_map.items():
            if cmd in allowed and cmd.lower().startswith(word_lower):
                yield Completion(
                    text=cmd,
                    start_position=-len(word),
                    display=cmd,
                    display_meta=desc,
                )


class ChatLexer(Lexer):
    """Lexer that styles Markdown formatting and Rich markup tags in conversation_area."""

    def lex_document(self, document):
        lines = document.lines
        num_lines = len(lines)

        in_code_block = [False] * num_lines
        code = False
        for idx, line in enumerate(lines):
            if line.strip().startswith("```"):
                code = not code
                in_code_block[idx] = True
            else:
                in_code_block[idx] = code

        pattern = re.compile(
            r'(\[(\w+)\b[^\]]*\](.*?)\[/\2\])|'
            r'(\*\*(.*?)\*\*)|'
            r'(__([^_]+)__)|'
            r'(\*(.*?)\*)|'
            r'(_([^_]+)_)|'
            r'(`([^`]+)`)|'
            r'(\[(.*?)\]\((.*?)\))'
        )

        def parse_line_tokens(line: str, default_style: str = ""):
            result = []
            pos = 0
            for match in pattern.finditer(line):
                start, end = match.span()
                if start > pos:
                    result.append((default_style, line[pos:start]))

                full_match = match.group(1)

                rich_tag_color = match.group(2)
                rich_tag_content = match.group(3)
                bold_star = match.group(5)
                bold_under = match.group(7)
                italic_star = match.group(9)
                italic_under = match.group(11)
                code_content = match.group(13)
                link_text = match.group(15)

                if rich_tag_color:
                    style = f"fg:ansi{rich_tag_color}" if rich_tag_color != "bold" else "bold"
                    if default_style:
                        style = f"{default_style} {style}"
                    result.append((style, rich_tag_content))
                elif bold_star is not None or bold_under is not None:
                    txt = bold_star if bold_star is not None else bold_under
                    style = "bold" if not default_style else f"{default_style} bold"
                    result.append((style, txt))
                elif italic_star is not None or italic_under is not None:
                    txt = italic_star if italic_star is not None else italic_under
                    style = "italic" if not default_style else f"{default_style} italic"
                    result.append((style, txt))
                elif code_content is not None:
                    style = "fg:ansicyan"
                    result.append((style, code_content))
                elif link_text is not None:
                    style = "underline fg:ansiblue"
                    result.append((style, link_text))
                else:
                    result.append((default_style, full_match))

                pos = end

            if pos < len(line):
                result.append((default_style, line[pos:]))

            return result if result else [(default_style, "")]

        def get_line(lineno: int):
            if lineno >= num_lines:
                return [("", "")]

            line = lines[lineno]

            if in_code_block[lineno]:
                if line.strip().startswith("```"):
                    return [("bold fg:ansicyan", line)]
                return [("fg:ansicyan", line)]

            if line.startswith(">"):
                return parse_line_tokens(line, default_style="bold")

            if line.startswith("#"):
                return [("bold fg:ansiyellow", line)]

            if line.lstrip().startswith(("- ", "* ", "• ")):
                return parse_line_tokens(line)

            return parse_line_tokens(line)

        return get_line


class TUI:
    """Terminal User Interface application for cleankoda cli."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self.showing_shortcuts = False
        self.is_processing = False
        self._cancel_event: asyncio.Event | None = None

        self.conversation_area = TextArea(
            text="",
            scrollbar=True,
            read_only=True,
            wrap_lines=True,
            focusable=True,
            lexer=ChatLexer(),
        )
        self.render_conversation()

        self.input_field = TextArea(
            height=3,
            prompt="> ",
            multiline=False,
            wrap_lines=False,
            completer=SlashCommandCompleter(),
            complete_while_typing=True,
            auto_suggest=AutoSuggestFromHistory(),
        )

        self.status_line = TextArea(
            height=2,
            text=f"{self._get_status_line_1()}\n{self._get_status_line_2()}",
            multiline=True,
            wrap_lines=True,
        )

        self.root_container = HSplit([
            self.conversation_area,
            Frame(self.input_field),
            self.status_line,
        ])

        self.float_container = FloatContainer(
            content=self.root_container,
            floats=[
                Float(
                    content=CompletionsMenu(max_height=8, scroll_offset=1),
                    xcursor=True,
                    ycursor=True,
                )
            ],
        )
        self.layout = Layout(self.float_container, focused_element=self.input_field)

        self.kb = KeyBindings()
        self._register_keybindings()

        self.input_field.accept_handler = self._accept_handler

        self.app = Application(
            layout=self.layout,
            key_bindings=self.kb,
            full_screen=True,
            mouse_support=True,
            style=TUI_STYLE,
        )
        self.app.float_container = self.float_container
        self.app.tui = self

        get_session_state().subscribe(self._on_state_updated)

    def _format_header(self) -> str:
        """Build the initial banner header shown at the top of conversation_area."""
        return (
            BANNER
            + "\n"
            + f" cleankoda v{get_version()}\n"
            + ("─" * 47)
            + "\n"
        )

    def _format_conversation_from_memory(self) -> str:
        """Render persisted conversation turns from agent memory for display."""
        parts: list[str] = [self._format_header()]

        for msg in self.agent.memory.messages:
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role in ("system", "tool", None):
                continue

            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)

            if role == "user":
                if isinstance(content, str) and content.strip():
                    formatted_user = "\n".join(f"> {line}" for line in content.splitlines())
                    parts.append(f"\n\n{formatted_user}\n")
                continue

            if role == "assistant":
                assistant_lines: list[str] = []
                if isinstance(content, str) and content.strip():
                    indented_content = "\n".join(f"  {line}" for line in content.splitlines())
                    assistant_lines.append(indented_content)

                tool_calls = (
                    msg.get("tool_calls") if isinstance(msg, dict) else getattr(msg, "tool_calls", None)
                )
                if tool_calls:
                    for tool_call in tool_calls:
                        func = (
                            tool_call.get("function")
                            if isinstance(tool_call, dict)
                            else getattr(tool_call, "function", None)
                        )
                        func_name = (
                            func.get("name", "unknown")
                            if isinstance(func, dict)
                            else getattr(func, "name", "unknown")
                        ) if func else "unknown"
                        func_args = (
                            func.get("arguments", "")
                            if isinstance(func, dict)
                            else getattr(func, "arguments", "")
                        ) if func else ""
                        display_str = self.agent.llm_service.format_tool_call_display(
                            func_name, func_args
                        )
                        assistant_lines.append(f"  {display_str}")

                if assistant_lines:
                    parts.append("\n" + "\n".join(assistant_lines) + "\n")

        return "".join(parts)

    def render_conversation(self) -> None:
        """Rebuild conversation_area content from agent memory and scroll to the end."""
        rendered = self._format_conversation_from_memory()
        self.conversation_area.text = rendered
        self.conversation_area.buffer.cursor_position = len(rendered)

    def _on_state_updated(self, state: SessionState) -> None:
        self.update_status_line()
        try:
            if hasattr(self, "app") and self.app:
                self.app.invalidate()
        except Exception:
            pass

    def on_status_changed(self, status: str = "") -> None:
        self._on_state_updated(get_session_state())

    @property
    def cancel_event(self) -> asyncio.Event:
        if self._cancel_event is None:
            self._cancel_event = asyncio.Event()
        return self._cancel_event

    def _format_sandbox_status(self) -> str:
        """Format the active sandbox and its real isolation level for the status bar."""
        sandbox = self.agent.sandbox
        if not sandbox.is_available:
            return "✖ UNAVAILABLE (fail-closed)"

        level = sandbox.isolation_level
        sb_image = sandbox.get_sandbox_image()
        if level == IsolationLevel.PROCESS_DEV_ONLY or not sb_image or sb_image.id == "host":
            return "⚠ DEV-ONLY PROCESS"
        if level == IsolationLevel.HARDENED_DOCKER:
            return f"{sb_image.name} · hardened"
        return f"{sb_image.name} · {level.value}"

    def _get_status_line_1(self) -> str:
        sb_status = self._format_sandbox_status()
        state = self.agent.session_state
        active_cfg = self.agent.app_config
        usage = self.agent.memory.get_usage_summary()
        tokens_display = (
            f"{usage.total_tokens:,} ({usage.cached_tokens:,} cached)"
            if usage.cached_tokens > 0
            else f"{usage.total_tokens:,}"
        )
        return (
            f"State: [{state.activity.value}] | Model: [{active_cfg.model}] | "
            f"Sandbox: [{sb_status}] | Tokens: [{tokens_display}] | "
            f"Cost: [{usage.format_cost()}]"
        )

    def append_conversation(self, text: str) -> None:
        """Append text to the conversation area, scroll to bottom, and invalidate the UI."""
        self.conversation_area.text += text
        self.conversation_area.buffer.cursor_position = len(self.conversation_area.text)
        if hasattr(self, "app") and self.app:
            self.app.invalidate()

    def render_agent_event(self, event: AgentEvent) -> None:
        """Render a structured Control Plane AgentEvent into the TUI conversation area."""
        if event.event_type == AgentEventType.AGENT_THOUGHT:
            delta = str(event.data.get("delta", ""))
            if delta:
                self.append_conversation(delta.replace("\n", "\n  "))
        elif event.event_type == AgentEventType.TOOL_CALL_STARTED:
            display = str(event.data.get("display", ""))
            if display:
                self.append_conversation(f"{display}\n  ")
        elif event.event_type == AgentEventType.POLICY_DENIED:
            reason = str(event.data.get("reason", "Policy denied"))
            self.append_conversation(f"[red]✖ Policy DENY: {reason}[/red]\n  ")
        elif event.event_type == AgentEventType.TASK_CANCELLED:
            msg = str(event.data.get("message", "Agent execution cancelled."))
            self.append_conversation(f"[yellow]{msg}[/yellow]\n  ")

    def _get_status_line_2(self) -> str:
        state = get_session_state()
        combined_status = state.get_combined_status()
        if combined_status:
            return combined_status
        else:
            active = get_active_issue()
            return f"Issue: [#{active.id} {active.title}]" if active else "Issue: [No active Issue]"


    def update_status_line(self) -> None:
        self.status_line.text = f"{self._get_status_line_1()}\n{self._get_status_line_2()}"

    def _register_keybindings(self) -> None:
        @self.kb.add("c-c")
        @self.kb.add("c-q")
        def _exit(event):
            event.app.exit()

        # Eingaben sind erlaubt, wenn der Agent im IDLE oder REVIEW Zustand ist:
        @Condition
        def is_input_allowed() -> bool:
            return (
                get_activity()
                in (
                    AgentActivity.IDLE,
                    AgentActivity.REVIEWING_PLAN,
                    AgentActivity.REVIEWING_CODE,
                )
                and not self.is_processing
            )

        @self.kb.add("c-o", eager=True)
        def _show_shortcuts(event):
            self.showing_shortcuts = True
            self.input_field.read_only = True
            self.update_status_line()
            event.app.invalidate()

        @self.kb.add("escape", eager=True, filter=~is_input_allowed)
        def _handle_escape(event):
            if self.is_processing:
                self.cancel_event.set()
            if self.input_field.text.lstrip().startswith("/"):
                self.input_field.text = ""
            self.showing_shortcuts = False
            if not self.is_processing:
                self.input_field.read_only = False
            self.update_status_line()
            event.app.invalidate()

        @self.kb.add(
            "enter",
            filter=(has_completions | completion_is_selected) & is_input_allowed,
        )
        def _accept_completion(event):
            buff = event.current_buffer
            if buff.complete_state:
                completion = buff.complete_state.current_completion
                if completion is None and buff.complete_state.completions:
                    completion = buff.complete_state.completions[0]
                if completion:
                    buff.apply_completion(completion)
                buff.complete_state = None

        # --- Keyboard scrolling (keeps focus in the input field) ---
        b = self.conversation_area.buffer
        @self.kb.add("pageup")
        def _scroll_page_up(event):
            b.cursor_up(count=15)

        @self.kb.add("pagedown")
        def _scroll_page_down(event):
            b.cursor_down(count=15)

        @self.kb.add("c-up")
        def _scroll_ctrl_up(event):
            b.cursor_up(count=3)

        @self.kb.add("c-down")
        def _scroll_ctrl_down(event):
            b.cursor_down(count=3)

        # Arrow keys (Up/Down) scroll the conversation when input is empty
        @Condition
        def is_input_empty() -> bool:
            return len(self.input_field.text) == 0

        @self.kb.add("up", filter=is_input_empty)
        def _arrow_up(event):
            b.cursor_up(count=2)

        @self.kb.add("down", filter=is_input_empty)
        def _arrow_down(event):
            b.cursor_down(count=2)

        # --- Mouse wheel scrolling & focus guard ---
        def conversation_mouse_handler(mouse_event):
            # Scroll the conversation buffer on mouse wheel events
            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                b.cursor_up(count=4)
                return None
            elif mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                b.cursor_down(count=4)
                return None

            # Keep focus in the input field on mouse clicks in conversation_area
            self.app.layout.focus(self.input_field)
            return None

        self.conversation_area.window.content.mouse_handler = conversation_mouse_handler


    def _accept_handler(self, buff) -> None:
        if self.input_field.read_only or self.is_processing:
            return
        user_input = self.input_field.text.strip()
        if not user_input:
            return

        self.input_field.text = ""
        asyncio.create_task(self._safe_stream_response(user_input))

    async def _safe_stream_response(self, user_text: str) -> None:
        self.is_processing = True
        self.input_field.read_only = True
        try:
            await self.stream_response(user_text)
        except Exception as e:
            self.conversation_area.text += f"\n\n[Error]: {e}\n"
            self.conversation_area.buffer.cursor_position = len(self.conversation_area.text)
        finally:
            self.is_processing = False
            self.showing_shortcuts = False
            self.input_field.read_only = False
            self.input_field.text = ""
            self.input_field.buffer.cursor_position = 0
            self.update_status_line()
            try:
                self.app.layout.focus(self.input_field)
            except Exception:
                pass
            self.app.invalidate()
            await asyncio.sleep(0.01)
            try:
                self.app.layout.focus(self.input_field)
            except Exception:
                pass
            self.app.invalidate()

    async def stream_response(self, user_text: str) -> None:
        if user_text.startswith("/"):
            ctx = CommandContext(memory=self.agent.memory, app=self.app, agent=self.agent)
            result = await registry.dispatch_async(user_text, ctx)
            if result.output:
                self.conversation_area.text += f"\n\n[System]: {result.output}\n"
                self.conversation_area.buffer.cursor_position = len(self.conversation_area.text)
                self.app.invalidate()
            self.update_status_line()
            if result.should_exit:
                self.app.exit()
            return

        formatted_user = "\n".join(f"> {line}" for line in user_text.splitlines()) if user_text else f"> {user_text}"
        self.conversation_area.text += f"\n\n{formatted_user}\n\n  "
        self.conversation_area.buffer.cursor_position = len(self.conversation_area.text)
        self.app.invalidate()

        self.agent.memory.add_user(user_text)

        self.cancel_event.clear()

        current_act = get_activity()
        if current_act == AgentActivity.REVIEWING_PLAN:
            set_status("action_hint", "Refining plan...")
            set_activity(AgentActivity.PLANNING)
        elif current_act == AgentActivity.REVIEWING_CODE:
            clear_status("action_hint")
            set_activity(AgentActivity.CODING, "Applying feedback")

        try:
            async for event in self.agent.run_events(
                cancel_event=self.cancel_event,
            ):
                self.render_agent_event(event)
        finally:
            if current_act == AgentActivity.REVIEWING_PLAN:
                set_activity(AgentActivity.REVIEWING_PLAN, "Plan ready for review")
                set_status(
                    "action_hint",
                    "Run '/execute' to start, type feedback to refine, or '/abort' to discard",
                )
            elif current_act == AgentActivity.REVIEWING_CODE:
                set_activity(AgentActivity.REVIEWING_CODE, "Reviewing changes")
                set_status(
                    "action_hint",
                    "Run '/execute' to continue, type feedback to modify, or '/abort' to pause",
                )

    def run(self) -> None:
        self.update_status_line()

        async def _run() -> None:
            if self.agent.sandbox:
                await self.agent.sandbox.start_async()
            await self.app.run_async()

        try:
            asyncio.run(_run())
        finally:
            if self.agent.sandbox:
                self.agent.sandbox.stop()


def run_tui(agent: Agent) -> None:
    """Start the interactive TUI application with the provided Agent instance."""
    tui = TUI(agent)
    tui.run()
