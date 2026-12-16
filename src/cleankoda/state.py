"""Reactive session state supporting both per-session instances and local CLI singleton."""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from cleankoda.its.config import IssueState


class AgentActivity(Enum):
    IDLE = "Idle"
    PLANNING = "Planning"
    REVIEWING_PLAN = "Reviewing Plan"
    CODING = "Coding"
    TESTING = "Testing"
    REVIEWING_CODE = "Reviewing Code"
    ERROR = "Error"


@dataclass
class ActiveIssueContext:
    id: str
    title: str
    description: str
    state: IssueState
    state_id: str | None = None
    state_name: str | None = None
    url: str | None = None

    def to_system_prompt_snippet(self) -> str:
        """Format the issue as a fixed context section for the LLM."""
        desc = self.description.strip() or "No description available."
        return (
            "\n\n=== ACTIVE TICKET / USER STORY ===\n"
            f"ID: {self.id}\n"
            f"Title: {self.title}\n"
            f"State: {self.state}\n"
            f"Description & Criteria:\n{desc}\n"
            "====================================\n"
            "Take into account the specifications, criteria, and constraints of this ticket "
            "during all planning, code generation, and responses.\n"
        )


GLOBAL_COMMANDS = {"/help", "/exit", "/quit", "/clear", "/cost", "/audit"}

ALLOWED_COMMANDS: dict[AgentActivity, set[str]] = {
    AgentActivity.IDLE: {
        *GLOBAL_COMMANDS,
        # Configuration
        "/provider",
        "/model",
        "/temp",
        "/sandbox",
        "/issue",
        # Workflow start
        "/plan",
        "/execute",
        "/resume",
    },
    AgentActivity.REVIEWING_PLAN: {
        *GLOBAL_COMMANDS,
        "/execute",
        "/abort",
    },
    AgentActivity.REVIEWING_CODE: {
        *GLOBAL_COMMANDS,
        "/execute",
        "/abort",
        "/diff",
    },
    AgentActivity.PLANNING: set(),
    AgentActivity.CODING: set(),
    AgentActivity.TESTING: set(),
    AgentActivity.ERROR: {*GLOBAL_COMMANDS, "/abort"},
}


@dataclass
class SessionState:
    """Observable per-session state container (instantiable per remote or local session)."""

    activity: AgentActivity = AgentActivity.IDLE
    active_issue: ActiveIssueContext | None = None
    current_task_description: str | None = None
    last_error: str | None = None
    status_slots: dict[str, str] = field(default_factory=dict)
    _listeners: list[Callable[["SessionState"], None]] = field(
        default_factory=list, repr=False
    )

    def subscribe(self, callback: Callable[["SessionState"], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener(self)
            except Exception:
                pass

    def get_combined_status(self) -> str:
        if not self.status_slots:
            return ""
        return " | ".join(self.status_slots.values())

    def set_activity(
        self,
        activity: AgentActivity,
        task_description: str | None = None,
    ) -> None:
        self.activity = activity
        self.current_task_description = task_description
        if activity != AgentActivity.ERROR:
            self.last_error = None
        self.notify()

    def set_error(self, error_message: str) -> None:
        self.activity = AgentActivity.ERROR
        self.last_error = error_message
        self.notify()

    def set_active_issue(self, issue: ActiveIssueContext | None) -> None:
        self.active_issue = issue
        self.notify()

    def clear_active_issue(self) -> None:
        self.active_issue = None
        self.notify()

    def set_status(self, source: str, message: str) -> None:
        self.status_slots[source] = message
        self.notify()

    def clear_status(self, source: str) -> None:
        if source in self.status_slots:
            del self.status_slots[source]
            self.notify()

    def get_allowed_commands(self) -> set[str]:
        return ALLOWED_COMMANDS.get(self.activity, set())

    def is_command_allowed(self, command_name: str) -> bool:
        cmd = command_name.strip().split()[0].lower()
        return cmd in self.get_allowed_commands()


_session_state = SessionState()


def get_session_state() -> SessionState:
    return _session_state


def get_activity() -> AgentActivity:
    return _session_state.activity


def set_activity(
    activity: AgentActivity, task_description: str | None = None
) -> None:
    _session_state.set_activity(activity, task_description)


def set_error_state(error_message: str) -> None:
    _session_state.set_error(error_message)


def set_active_issue(issue: ActiveIssueContext | None) -> None:
    _session_state.set_active_issue(issue)


def get_active_issue() -> ActiveIssueContext | None:
    return _session_state.active_issue


def clear_active_issue() -> None:
    _session_state.clear_active_issue()


def set_status(source: str, message: str) -> None:
    _session_state.set_status(source, message)


def clear_status(source: str) -> None:
    _session_state.clear_status(source)


def get_allowed_commands() -> set[str]:
    """Return all slash commands permitted in the current session activity state."""
    return _session_state.get_allowed_commands()


def is_command_allowed(command_name: str) -> bool:
    """Return True if the given slash command is allowed in the current state."""
    return _session_state.is_command_allowed(command_name)
