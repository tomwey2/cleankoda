from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any
import unicodedata

from cleankoda.memory.memory import Memory

MAX_CONVERSATION_SLUG_LENGTH = 30

_UMLAUT_MAP = str.maketrans({
    "ä": "ae",
    "ö": "oe",
    "ü": "ue",
    "ß": "ss",
})

_GREETING_ONLY_WORDS = frozenset({
    "hi", "hey", "hello", "hallo", "moin", "servus", "yo", "test", "ping",
})

_STOP_WORDS = frozenset({
    # English
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "could",
    "do", "does", "for", "from", "have", "help", "how", "i", "if", "in", "is",
    "it", "me", "my", "need", "of", "on", "or", "please", "should", "so",
    "that", "the", "this", "to", "want", "we", "what", "when", "where", "why",
    "will", "with", "would", "you", "your",
    # German
    "aber", "als", "am", "an", "auch", "auf", "aus", "bei", "bin", "bis",
    "bitte", "da", "damit", "dann", "das", "dass", "dein", "dem", "den",
    "der", "des", "die", "dir", "doch", "du", "ein", "eine", "einem",
    "einen", "einer", "es", "fuer", "fur", "habe", "haben", "hat", "hier",
    "ich", "ihr", "im", "in", "ist", "kann", "kannst", "kein", "keine",
    "koennen", "mal", "mein", "mich", "mir", "mit", "moechte", "muss",
    "nach", "nicht", "noch", "nun", "nur", "ob", "oder", "sehr", "sein",
    "sich", "sie", "sind", "so", "soll", "sollen", "ueber", "um", "und",
    "uns", "unser", "vom", "von", "vor", "warum", "was", "weil", "wenn",
    "wer", "wie", "wir", "wird", "wo", "wollen", "zu", "zum", "zur",
})


def _extract_tokens(text: str) -> list[str]:
    """Normalize text and extract lowercase ASCII alphanumeric word tokens."""
    cleaned = re.sub(r"https?://\S+", " ", text)
    cleaned = cleaned.replace("```", " ").lower().translate(_UMLAUT_MAP)
    ascii_text = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    return re.findall(r"[a-z0-9]+", ascii_text)


def generate_conversation_slug(
    messages: list[dict[str, Any] | Any],
    max_length: int = MAX_CONVERSATION_SLUG_LENGTH,
) -> str:
    """Derive a short, filename-safe topic slug (up to max_length chars) from conversation messages."""
    user_texts: list[str] = []
    assistant_texts: list[str] = []

    for msg in messages:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            user_texts.append(content.strip())
        elif role == "assistant":
            assistant_texts.append(content.strip())

    chosen_tokens: list[str] = []
    fallback_tokens: list[str] = []

    for text in user_texts:
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), text)
        tokens = _extract_tokens(first_line)
        if not tokens:
            continue
        if not fallback_tokens:
            fallback_tokens = tokens
        if any(t not in _GREETING_ONLY_WORDS for t in tokens):
            chosen_tokens = tokens
            break

    if not chosen_tokens:
        chosen_tokens = fallback_tokens

    if not chosen_tokens:
        for text in assistant_texts:
            first_line = next((line.strip() for line in text.splitlines() if line.strip()), text)
            tokens = _extract_tokens(first_line)
            if tokens:
                chosen_tokens = tokens
                break

    if not chosen_tokens:
        return "conversation"

    meaningful = [t for t in chosen_tokens if t not in _STOP_WORDS]
    selected = meaningful if meaningful else chosen_tokens

    parts: list[str] = []
    current_len = 0
    for token in selected:
        if parts and parts[-1] == token:
            continue
        if not parts:
            if len(token) > max_length:
                parts.append(token[:max_length])
                break
            parts.append(token)
            current_len = len(token)
        else:
            if current_len + 1 + len(token) > max_length:
                break
            parts.append(token)
            current_len += 1 + len(token)

    slug = "-".join(parts).strip("-")
    return slug or "conversation"


class MemoryInFile(Memory):
    """File-persisted memory handler for LLM chat conversations.

    Extends `Memory` to automatically synchronize conversation history with a formatted
    JSON log file on disk upon every message modification.
    """

    def __init__(
        self,
        file: Path | str,
        system_prompt: str | None = None,
        initial_messages: list[dict[str, Any] | Any] | None = None,
    ) -> None:
        """Initializes MemoryInFile with file persistence support.

        If a file path is provided and the file already exists on disk, it is deleted and
        re-initialized fresh for the new session.

        Args:
            file: file path to save memory state in JSON format.
            system_prompt: Optional initial system prompt string.
            initial_messages: Optional list of initial messages.
        """
        self._file: Path= Path(file)
        if self._file and self._file.parent:
            self._file.parent.mkdir(parents=True, exist_ok=True)

        self._messages: list[dict[str, Any] | Any] = []
        if not self.load_memory():
            super().__init__(system_prompt=system_prompt, initial_messages=initial_messages)
        elif system_prompt:
            has_system = any(
                (isinstance(m, dict) and m.get("role") == "system")
                or getattr(m, "role", None) == "system"
                for m in self._messages
            )
            if not has_system:
                self._messages.insert(0, {"role": "system", "content": system_prompt})
                self._save_memory()


    def load_memory(self, file_path: Path | None = None) -> bool:
        """Loads chat messages from a JSON file into memory.

        Args:
            file_path: Optional path to the JSON log file. If omitted, uses the configured `file`.

        Returns:
            bool: True if messages were successfully loaded from the file, False otherwise.
        """
        target_file = Path(file_path) if file_path else self._file
        if not target_file or not target_file.is_file():
            return False
        try:
            with open(target_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list) and len(data) > 0:
                self._messages = data
                return True
        except Exception:
            pass
        return False

    @property
    def file(self) -> Path:
        """Returns the current log file path."""
        return self._file

    @file.setter
    def file(self, value: Path) -> None:
        """Sets or changes the log file path and triggers an immediate save.

        Args:
            value: New log file path (str or Path) or None to disable file persistence.
        """
        self._file = Path(value) if value else None
        if self._file and self._file.parent:
            self._file.parent.mkdir(parents=True, exist_ok=True)
        self._save_memory()

    def get_conversations_dir(self, archive_dir: Path | str | None = None) -> Path:
        """Return the directory used for archived conversation JSON files."""
        if archive_dir is not None:
            return Path(archive_dir)
        return self._file.parent / "conversations" if self._file else Path(".agents/conversations")

    def list_archived_conversations(self, archive_dir: Path | str | None = None) -> list[Path]:
        """List archived conversation JSON files sorted newest-first."""
        target_dir = self.get_conversations_dir(archive_dir)
        if not target_dir.is_dir():
            return []
        files = [p for p in target_dir.glob("*.json") if p.is_file()]
        files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        return files

    def archive(self, archive_dir: Path | str | None = None) -> Path | None:
        """Archive the current conversation to a dated JSON file before clearing.

        Saves into `<memory_dir>/conversations/YYYYMMDD_<slug>.json` (defaulting to
        `.agents/conversations/`). Returns the archived file path, or None if there
        are no non-system messages to archive.
        """
        has_conversation = any(
            (m.get("role") if isinstance(m, dict) else getattr(m, "role", None)) != "system"
            for m in self._messages
        )
        if not has_conversation:
            return None

        target_dir = self.get_conversations_dir(archive_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        date_prefix = datetime.now().strftime("%Y%m%d")
        slug = generate_conversation_slug(self._messages, max_length=MAX_CONVERSATION_SLUG_LENGTH)

        candidate = target_dir / f"{date_prefix}_{slug}.json"
        counter = 2
        while candidate.exists():
            candidate = target_dir / f"{date_prefix}_{slug}_{counter}.json"
            counter += 1

        data = [self._message_to_dict(msg) for msg in self._messages]
        formatted_json = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        candidate.write_text(formatted_json + "\n", encoding="utf-8")
        return candidate

    def resume_from_file(
        self,
        archive_path: Path | str,
        archive_current: bool = True,
        archive_dir: Path | str | None = None,
    ) -> tuple[bool, Path | None]:
        """Load an archived conversation into active memory and persist it to memory.json.

        Optionally archives the current active conversation first (if it contains
        non-system messages). Returns `(success, archived_current_path)`.
        """
        target_file = Path(archive_path)
        if not target_file.is_file():
            return False, None

        try:
            loaded_data = json.loads(target_file.read_text(encoding="utf-8"))
        except Exception:
            return False, None

        if not isinstance(loaded_data, list) or len(loaded_data) == 0:
            return False, None

        archived_current: Path | None = None
        if archive_current:
            archived_current = self.archive(archive_dir=archive_dir)

        self._messages = loaded_data
        self._save_memory()
        return True, archived_current

    def _save_memory(self) -> None:
        """Writes all stored messages to the log file as a formatted JSON array."""
        try:
            data = [self._message_to_dict(msg) for msg in self._messages]
            formatted_json = json.dumps(data, indent=2, ensure_ascii=False, default=str)
            with open(self._file, "w", encoding="utf-8") as f:
                f.write(formatted_json + "\n")
        except Exception:
            pass

    def __repr__(self) -> str:
        return f"MemoryInFile(messages_count={len(self._messages)}, log_file={self._file})"
