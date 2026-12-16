"""Control Plane pre-execution Policy Engine and immutable Audit Log."""

from collections import deque
from pathlib import Path, PurePosixPath
import re

from pydantic import BaseModel, Field

from cleankoda.shared.limits import (
    MAX_FILE_BYTES,
    MAX_RPC_TIMEOUT_S,
    MIN_RPC_TIMEOUT_S,
)
from cleankoda.shared.models import AuditDecision, AuditEntry
from cleankoda.shared.protocol import RpcMethod, RpcRequest, RpcResponse

BLOCKED_SYSTEM_PATHS = re.compile(
    r"(?:^|[\s;&|`$\(])(/etc|/proc|/sys|/root|/var|/dev)(?:/|[\s;&|`\)]|$)",
    re.IGNORECASE,
)

DANGEROUS_TRAVERSAL = re.compile(r"\.\./\.\./")

ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset({
    ".env.example",
    ".env.template",
    ".env.dist",
    ".env.sample",
})


class PolicyViolationError(PermissionError):
    """Raised when the Control Plane Policy Engine rejects an RPC request before dispatch."""

    def __init__(self, reason: str, rpc_id: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.rpc_id = rpc_id


class PolicyConfig(BaseModel):
    """Configurable security thresholds enforced by PolicyEngine."""

    max_rpc_calls_per_session: int = Field(default=500, ge=1)
    max_file_bytes: int = Field(default=MAX_FILE_BYTES, ge=1)
    min_timeout_s: float = Field(default=MIN_RPC_TIMEOUT_S, gt=0.0)
    max_timeout_s: float = Field(default=MAX_RPC_TIMEOUT_S, gt=0.0)
    block_dotenv_files: bool = True
    block_git_hook_writes: bool = True
    enforce_shell_guardrails: bool = True


class AuditLog:
    """In-memory ring buffer with optional append-only JSONL persistence for RPC audit entries."""

    def __init__(
        self,
        max_entries: int = 1000,
        log_file: Path | str | None = None,
    ) -> None:
        self._entries: deque[AuditEntry] = deque(maxlen=max_entries)
        self._log_path: Path | None = Path(log_file) if log_file is not None else None

    def record(self, entry: AuditEntry) -> None:
        """Append an audit entry to memory and optionally flush it to the JSONL log file."""
        self._entries.append(entry)
        if self._log_path is not None:
            try:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._log_path, "a", encoding="utf-8") as handle:
                    handle.write(entry.model_dump_json() + "\n")
            except OSError:
                pass

    def list_entries(
        self,
        limit: int = 50,
        sandbox_id: str | None = None,
    ) -> list[AuditEntry]:
        """Return up to `limit` most recent audit entries (optionally filtered by sandbox_id)."""
        entries = list(self._entries)
        if sandbox_id is not None:
            entries = [e for e in entries if e.sandbox_id == sandbox_id]
        if limit <= 0:
            return []
        return entries[-limit:]

    def summary(self) -> dict[str, int]:
        """Return aggregate counts of recorded ALLOW and DENY decisions."""
        allow_count = sum(1 for e in self._entries if e.decision == AuditDecision.ALLOW)
        deny_count = sum(1 for e in self._entries if e.decision == AuditDecision.DENY)
        return {
            "total": len(self._entries),
            "allow": allow_count,
            "deny": deny_count,
        }


class PolicyEngine:
    """Evaluates every tool RPC before it crosses from Control Plane into Data Plane."""

    def __init__(
        self,
        config: PolicyConfig | None = None,
        audit_log: AuditLog | None = None,
    ) -> None:
        self.config: PolicyConfig = config or PolicyConfig()
        self.audit_log: AuditLog = audit_log or AuditLog()
        self._rpc_counts: dict[str, int] = {}

    def _deny(self, sandbox_id: str, request: RpcRequest, reason: str) -> PolicyViolationError:
        self.audit_log.record(
            AuditEntry(
                sandbox_id=sandbox_id,
                rpc_id=request.rpc_id,
                method=request.method,
                decision=AuditDecision.DENY,
                reason=reason,
                exit_code=126,
            )
        )
        return PolicyViolationError(reason=reason, rpc_id=request.rpc_id)

    def _validate_relative_path(
        self,
        raw_path: object,
        *,
        for_write: bool = False,
    ) -> str | None:
        """Return an error reason string if raw_path violates path confinement, else None."""
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            return "Policy Violation: path must be a non-empty string without null bytes."

        normalized = raw_path.replace("\\", "/")
        posix_path = PurePosixPath(normalized)

        if posix_path.is_absolute() or normalized.startswith("~"):
            return f"Policy Violation: absolute or home-relative path '{raw_path}' is forbidden."

        parts = posix_path.parts
        if ".." in parts:
            return f"Policy Violation: path traversal ('..') in '{raw_path}' is forbidden."

        if self.config.block_dotenv_files:
            for part in parts:
                lowered = part.lower()
                if (lowered == ".env" or lowered.startswith(".env.")) and (
                    lowered not in ALLOWED_ENV_TEMPLATES
                ):
                    return (
                        f"Policy Violation: access to secret environment file '{raw_path}' "
                        "is forbidden. Use '.env.example' instead."
                    )

        if for_write and self.config.block_git_hook_writes:
            lowered_parts = [p.lower() for p in parts]
            for idx, part in enumerate(lowered_parts):
                if part == ".git" and idx + 1 < len(lowered_parts):
                    next_part = lowered_parts[idx + 1]
                    if next_part in ("hooks", "config"):
                        return (
                            f"Policy Violation: writing to protected Git path '{raw_path}' "
                            "is forbidden."
                        )

        return None

    def evaluate(self, sandbox_id: str, request: RpcRequest) -> None:
        """Validate an RPC request before Data Plane dispatch; raise PolicyViolationError on DENY."""
        current_count = self._rpc_counts.get(sandbox_id, 0)
        if current_count >= self.config.max_rpc_calls_per_session:
            raise self._deny(
                sandbox_id,
                request,
                f"Policy Violation: RPC quota exceeded ({self.config.max_rpc_calls_per_session} calls).",
            )

        if not (self.config.min_timeout_s <= request.timeout_s <= self.config.max_timeout_s):
            raise self._deny(
                sandbox_id,
                request,
                (
                    f"Policy Violation: timeout {request.timeout_s}s outside allowed bounds "
                    f"[{self.config.min_timeout_s}s, {self.config.max_timeout_s}s]."
                ),
            )

        params = request.params

        if request.method == RpcMethod.FS_READ:
            err = self._validate_relative_path(params.get("path"), for_write=False)
            if err:
                raise self._deny(sandbox_id, request, err)

        elif request.method == RpcMethod.FS_WRITE:
            err = self._validate_relative_path(params.get("path"), for_write=True)
            if err:
                raise self._deny(sandbox_id, request, err)
            content = params.get("content")
            if not isinstance(content, str):
                raise self._deny(
                    sandbox_id,
                    request,
                    "Policy Violation: 'content' must be a string.",
                )
            byte_len = len(content.encode("utf-8"))
            if byte_len > self.config.max_file_bytes:
                raise self._deny(
                    sandbox_id,
                    request,
                    f"Policy Violation: payload size ({byte_len} bytes) exceeds limit ({self.config.max_file_bytes} bytes).",
                )

        elif request.method == RpcMethod.FS_LIST:
            err = self._validate_relative_path(params.get("path", "."), for_write=False)
            if err:
                raise self._deny(sandbox_id, request, err)

        elif request.method == RpcMethod.FS_GLOB:
            err = self._validate_relative_path(params.get("path", "."), for_write=False)
            if err:
                raise self._deny(sandbox_id, request, err)
            pattern = params.get("pattern")
            pat_err = self._validate_relative_path(pattern, for_write=False)
            if pat_err:
                raise self._deny(sandbox_id, request, pat_err)

        elif request.method == RpcMethod.EXEC_SHELL:
            command = params.get("command")
            if not isinstance(command, str) or not command.strip():
                raise self._deny(
                    sandbox_id,
                    request,
                    "Policy Violation: shell command must be a non-empty string.",
                )
            if self.config.enforce_shell_guardrails:
                sys_match = BLOCKED_SYSTEM_PATHS.search(command)
                if sys_match:
                    blocked_dir = sys_match.group(1)
                    raise self._deny(
                        sandbox_id,
                        request,
                        (
                            f"Security Error: Access to system directory '{blocked_dir}' is "
                            "forbidden. Commands must operate strictly within the project workspace."
                        ),
                    )
                if DANGEROUS_TRAVERSAL.search(command):
                    raise self._deny(
                        sandbox_id,
                        request,
                        "Security Error: Path traversal outside the workspace ('../../') is forbidden.",
                    )

        self._rpc_counts[sandbox_id] = current_count + 1

    def record_result(
        self,
        sandbox_id: str,
        request: RpcRequest,
        response: RpcResponse,
    ) -> None:
        """Record an ALLOW audit entry once the Data Plane RPC finishes."""
        self.audit_log.record(
            AuditEntry(
                sandbox_id=sandbox_id,
                rpc_id=request.rpc_id,
                method=request.method,
                decision=AuditDecision.ALLOW,
                reason=response.error or "ok",
                duration_ms=response.duration_ms,
                exit_code=response.exit_code,
                truncated=response.truncated,
                timed_out=response.timed_out,
            )
        )

    def record_denial(self, sandbox_id: str, request: RpcRequest, reason: str) -> None:
        """Record a DENY audit entry (e.g., when a sandbox is unavailable/fail-closed)."""
        self._deny(sandbox_id, request, reason)
