"""Zero-dependency in-sandbox JSON-RPC tool agent.

Reads a single JSON RPC request from stdin, executes the requested filesystem,
shell, or inspection operation strictly confined to SANDBOX_WORKSPACE, and
writes a single-line JSON RPC response to stdout.
"""

import errno
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

WORKSPACE = Path(os.environ.get("SANDBOX_WORKSPACE", "/workspace")).resolve()
MAX_OUTPUT_BYTES = int(os.environ.get("SANDBOX_MAX_OUTPUT_BYTES", "65536"))
MAX_FILE_BYTES = int(os.environ.get("SANDBOX_MAX_FILE_BYTES", "512000"))
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
MIN_TIMEOUT_S = 0.5

_SENSITIVE_KEY_MARKERS = (
    "CONTROL_PLANE_",
    "_API_KEY",
    "_SECRET",
    "_TOKEN",
    "PASSWORD",
)


class WorkspacePathError(PermissionError):
    """Raised when a requested path escapes the confined sandbox workspace."""


def _is_sensitive_env_key(key: str) -> bool:
    """Return True if an environment variable name looks like a credential or secret."""
    upper = key.upper()
    return any(marker in upper for marker in _SENSITIVE_KEY_MARKERS)


def _scrubbed_child_env() -> dict[str, str]:
    """Return a clean environment dictionary for child shell commands."""
    env = {k: v for k, v in os.environ.items() if not _is_sensitive_env_key(k)}
    env.setdefault("TERM", "dumb")
    env.setdefault("CI", "true")
    env["SANDBOX_WORKSPACE"] = str(WORKSPACE)
    return env


def _resolve_workspace_path(rel_path: str) -> Path:
    """Resolve a relative path strictly inside WORKSPACE, blocking traversal and symlink escapes."""
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise WorkspacePathError("Invalid path: path must be a non-empty string without null bytes.")

    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise WorkspacePathError(f"Access denied: absolute path '{rel_path}' is forbidden.")

    raw_target = WORKSPACE / candidate
    if raw_target.is_symlink():
        resolved_link = raw_target.resolve()
        if not resolved_link.is_relative_to(WORKSPACE):
            raise WorkspacePathError(
                f"Access denied: symlink '{rel_path}' resolves outside workspace."
            )

    resolved = raw_target.resolve()
    if not resolved.is_relative_to(WORKSPACE):
        raise WorkspacePathError(f"Access denied: '{rel_path}' escapes workspace root.")

    return resolved


def _handle_fs_read(params: dict[str, Any]) -> dict[str, Any]:
    """Read a UTF-8 file inside WORKSPACE up to MAX_FILE_BYTES."""
    rel_path = params.get("path")
    if not isinstance(rel_path, str):
        raise ValueError("Parameter 'path' is required and must be a string.")

    requested_max = params.get("max_bytes", MAX_FILE_BYTES)
    if not isinstance(requested_max, int) or requested_max <= 0:
        raise ValueError("Parameter 'max_bytes' must be a positive integer.")
    limit = min(requested_max, MAX_FILE_BYTES)

    target = _resolve_workspace_path(rel_path)
    if not target.exists():
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"File '{rel_path}' does not exist.",
        }
    if target.is_dir():
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"Path '{rel_path}' is a directory, not a file.",
        }

    with open(target, "rb") as handle:
        raw = handle.read(limit + 1)

    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]

    content = raw.decode("utf-8", errors="replace")
    return {
        "ok": True,
        "exit_code": 0,
        "truncated": truncated,
        "data": {
            "path": str(target.relative_to(WORKSPACE)),
            "content": content,
            "bytes": len(raw),
        },
    }


def _handle_fs_write(params: dict[str, Any]) -> dict[str, Any]:
    """Write a UTF-8 file inside WORKSPACE within MAX_FILE_BYTES."""
    rel_path = params.get("path")
    content = params.get("content")
    if not isinstance(rel_path, str):
        raise ValueError("Parameter 'path' is required and must be a string.")
    if not isinstance(content, str):
        raise ValueError("Parameter 'content' is required and must be a string.")

    encoded = content.encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"File payload exceeds maximum allowed size ({MAX_FILE_BYTES} bytes).",
        }

    target = _resolve_workspace_path(rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as handle:
        handle.write(encoded)

    return {
        "ok": True,
        "exit_code": 0,
        "data": {
            "path": str(target.relative_to(WORKSPACE)),
            "bytes_written": len(encoded),
        },
    }


def _handle_fs_list(params: dict[str, Any]) -> dict[str, Any]:
    """List immediate directory entries confined to WORKSPACE."""
    rel_path = params.get("path", ".")
    if not isinstance(rel_path, str):
        raise ValueError("Parameter 'path' must be a string.")

    target = _resolve_workspace_path(rel_path)
    if not target.exists():
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"Directory '{rel_path}' does not exist.",
        }
    if not target.is_dir():
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"Path '{rel_path}' is a file, not a directory.",
        }

    entries: list[dict[str, Any]] = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        entries.append({"name": item.name, "is_dir": item.is_dir()})

    return {
        "ok": True,
        "exit_code": 0,
        "data": {
            "path": str(target.relative_to(WORKSPACE)),
            "entries": entries,
        },
    }


def _handle_fs_glob(params: dict[str, Any]) -> dict[str, Any]:
    """Search files matching a glob pattern strictly inside WORKSPACE."""
    pattern = params.get("pattern")
    rel_path = params.get("path", ".")
    hidden = bool(params.get("hidden", False))
    limit = int(params.get("limit", 100))

    if not isinstance(pattern, str) or not pattern:
        raise ValueError("Parameter 'pattern' is required and must be a non-empty string.")
    if not isinstance(rel_path, str):
        raise ValueError("Parameter 'path' must be a string.")
    if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise WorkspacePathError(f"Access denied: invalid glob pattern '{pattern}'.")

    limit = max(1, min(limit, 1000))
    base_dir = _resolve_workspace_path(rel_path)
    if not base_dir.is_dir():
        return {
            "ok": False,
            "exit_code": 1,
            "error": f"Base path '{rel_path}' is not a valid directory.",
        }

    matches: list[str] = []
    truncated = False
    for item in base_dir.glob(pattern):
        resolved_item = item.resolve()
        if not resolved_item.is_relative_to(WORKSPACE):
            continue
        rel_item = resolved_item.relative_to(WORKSPACE)
        if not hidden and any(part.startswith(".") for part in rel_item.parts):
            continue
        matches.append(str(rel_item))
        if len(matches) >= limit:
            truncated = True
            break

    matches.sort()
    return {
        "ok": True,
        "exit_code": 0,
        "truncated": truncated,
        "data": {
            "pattern": pattern,
            "matches": matches,
        },
    }


def _read_stream_bounded(
    stream: Any,
    limit: int,
    bucket: bytearray,
    truncated_flag: list[bool],
) -> None:
    """Drain a pipe while storing at most `limit` bytes to prevent memory exhaustion."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = limit - len(bucket)
            if remaining > 0:
                bucket.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated_flag[0] = True
            else:
                truncated_flag[0] = True
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _kill_process_group(pid: int) -> None:
    """Force-terminate an entire POSIX process group with SIGKILL."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _handle_exec_shell(params: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """Execute a shell command in its own process group with byte caps and SIGKILL timeout."""
    command = params.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Parameter 'command' is required and must be a non-empty string.")

    shell_bin = shutil.which("bash") or "/bin/sh"
    effective_timeout = max(MIN_TIMEOUT_S, min(float(timeout_s), MAX_TIMEOUT_S))

    proc = subprocess.Popen(
        [shell_bin, "-c", command],
        cwd=str(WORKSPACE),
        env=_scrubbed_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_trunc = [False]
    stderr_trunc = [False]

    t_out = threading.Thread(
        target=_read_stream_bounded,
        args=(proc.stdout, MAX_OUTPUT_BYTES, stdout_buf, stdout_trunc),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_read_stream_bounded,
        args=(proc.stderr, MAX_OUTPUT_BYTES, stderr_buf, stderr_trunc),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        exit_code = proc.wait(timeout=effective_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = 124
        _kill_process_group(proc.pid)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass

    t_out.join(timeout=0.5)
    t_err.join(timeout=0.5)

    # Terminate any lingering background children holding stdout/stderr open.
    if t_out.is_alive() or t_err.is_alive():
        _kill_process_group(proc.pid)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    stdout_text = stdout_buf.decode("utf-8", errors="replace")
    stderr_text = stderr_buf.decode("utf-8", errors="replace")
    truncated = stdout_trunc[0] or stderr_trunc[0]

    error_msg = (
        f"Command timed out after {effective_timeout:g}s and process group was killed."
        if timed_out
        else None
    )
    return {
        "ok": (not timed_out) and exit_code == 0,
        "exit_code": exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "truncated": truncated,
        "timed_out": timed_out,
        "error": error_msg,
    }


def _probe_rootfs_readonly() -> bool:
    """Return True if writing outside the workspace to the container rootfs is blocked."""
    probe_targets = (
        Path("/opt/sandbox/.ro_probe"),
        Path("/.cleankoda_ro_probe"),
    )
    for probe in probe_targets:
        try:
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("probe")
            try:
                probe.unlink()
            except OSError:
                pass
            return False
        except OSError as exc:
            if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOENT):
                continue
    return True


def _handle_sys_inspect() -> dict[str, Any]:
    """Return non-sensitive runtime telemetry proving isolation boundaries."""
    env_keys = sorted(os.environ.keys())
    leaked_sensitive_keys = [k for k in env_keys if _is_sensitive_env_key(k)]
    return {
        "ok": True,
        "exit_code": 0,
        "data": {
            "uid": os.getuid() if hasattr(os, "getuid") else -1,
            "gid": os.getgid() if hasattr(os, "getgid") else -1,
            "hostname": socket.gethostname(),
            "workspace": str(WORKSPACE),
            "rootfs_readonly": _probe_rootfs_readonly(),
            "env_keys": env_keys,
            "leaked_sensitive_keys": leaked_sensitive_keys,
        },
    }


def dispatch_request(raw_request: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a decoded RPC request dictionary and return a response dictionary."""
    rpc_id = str(raw_request.get("rpc_id") or "rpc-unknown")
    method = str(raw_request.get("method") or "")
    params = raw_request.get("params") or {}
    timeout_s = float(raw_request.get("timeout_s", DEFAULT_TIMEOUT_S))

    started = time.perf_counter()
    base_response: dict[str, Any] = {
        "rpc_id": rpc_id,
        "method": method,
        "ok": False,
        "exit_code": 1,
        "stdout": "",
        "stderr": "",
        "data": {},
        "truncated": False,
        "timed_out": False,
        "duration_ms": 0.0,
        "error": None,
    }

    try:
        if not isinstance(params, dict):
            raise ValueError("RPC 'params' must be a JSON object.")

        if method == "fs.read":
            result = _handle_fs_read(params)
        elif method == "fs.write":
            result = _handle_fs_write(params)
        elif method == "fs.list":
            result = _handle_fs_list(params)
        elif method == "fs.glob":
            result = _handle_fs_glob(params)
        elif method == "exec.shell":
            result = _handle_exec_shell(params, timeout_s=timeout_s)
        elif method == "sys.inspect":
            result = _handle_sys_inspect()
        else:
            result = {
                "ok": False,
                "exit_code": 1,
                "error": f"Unsupported RPC method: '{method}'.",
            }
        base_response.update(result)
    except WorkspacePathError as exc:
        base_response["exit_code"] = 126
        base_response["error"] = str(exc)
    except Exception as exc:
        base_response["exit_code"] = 1
        base_response["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        base_response["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 2)

    return base_response


def main() -> None:
    """Single-shot stdin/stdout entrypoint for the in-sandbox JSON-RPC agent."""
    raw_input = sys.stdin.read()
    try:
        payload = json.loads(raw_input) if raw_input.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("RPC request must be a JSON object.")
    except Exception as exc:
        response = {
            "rpc_id": "rpc-invalid",
            "method": "sys.inspect",
            "ok": False,
            "exit_code": 1,
            "stdout": "",
            "stderr": "",
            "data": {},
            "truncated": False,
            "timed_out": False,
            "duration_ms": 0.0,
            "error": f"Invalid RPC JSON payload: {exc}",
        }
    else:
        response = dispatch_request(payload)

    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
