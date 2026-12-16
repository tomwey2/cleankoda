"""Security-boundary and functional unit tests for the in-sandbox JSON-RPC agent."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

RPC_AGENT_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "cleankoda"
    / "sandbox"
    / "rpc_agent.py"
)


def _invoke_rpc_agent(
    workspace: Path,
    payload: dict[str, Any],
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run rpc_agent.py as an isolated single-shot subprocess against `workspace`."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "SANDBOX_WORKSPACE": str(workspace),
        "SANDBOX_MAX_OUTPUT_BYTES": "4096",
        "SANDBOX_MAX_FILE_BYTES": "8192",
    }
    if extra_env:
        env.update(extra_env)

    completed = subprocess.run(
        [sys.executable, "-u", str(RPC_AGENT_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(workspace),
        timeout=15,
        check=False,
    )
    assert completed.stdout.strip(), f"Expected JSON stdout, got stderr: {completed.stderr}"
    return json.loads(completed.stdout.splitlines()[-1])


def test_fs_write_read_list_glob_happy_path(tmp_path: Path) -> None:
    write_res = _invoke_rpc_agent(
        tmp_path,
        {
            "rpc_id": "rpc-1",
            "method": "fs.write",
            "params": {"path": "src/hello.py", "content": "print('hello')\n"},
        },
    )
    assert write_res["ok"] is True
    assert write_res["data"]["path"] == "src/hello.py"
    assert write_res["data"]["bytes_written"] == len("print('hello')\n")

    read_res = _invoke_rpc_agent(
        tmp_path,
        {
            "rpc_id": "rpc-2",
            "method": "fs.read",
            "params": {"path": "src/hello.py"},
        },
    )
    assert read_res["ok"] is True
    assert read_res["data"]["content"] == "print('hello')\n"
    assert read_res["truncated"] is False

    list_res = _invoke_rpc_agent(
        tmp_path,
        {"rpc_id": "rpc-3", "method": "fs.list", "params": {"path": "."}},
    )
    assert list_res["ok"] is True
    assert list_res["data"]["entries"] == [{"name": "src", "is_dir": True}]

    glob_res = _invoke_rpc_agent(
        tmp_path,
        {"rpc_id": "rpc-4", "method": "fs.glob", "params": {"pattern": "**/*.py"}},
    )
    assert glob_res["ok"] is True
    assert glob_res["data"]["matches"] == ["src/hello.py"]


def test_path_traversal_and_absolute_paths_blocked(tmp_path: Path) -> None:
    for bad_path in ("../../etc/passwd", "/etc/passwd", "../outside.txt"):
        read_res = _invoke_rpc_agent(
            tmp_path,
            {"rpc_id": "rpc-trv", "method": "fs.read", "params": {"path": bad_path}},
        )
        assert read_res["ok"] is False
        assert read_res["exit_code"] == 126
        assert "Access denied" in (read_res["error"] or "")

        write_res = _invoke_rpc_agent(
            tmp_path,
            {
                "rpc_id": "rpc-trv-w",
                "method": "fs.write",
                "params": {"path": bad_path, "content": "x"},
            },
        )
        assert write_res["ok"] is False
        assert write_res["exit_code"] == 126


def test_symlink_escape_blocked(tmp_path: Path) -> None:
    outside_file = tmp_path.parent / "outside_secret_probe.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")
    try:
        symlink_path = tmp_path / "escape_link.txt"
        symlink_path.symlink_to(outside_file)

        read_res = _invoke_rpc_agent(
            tmp_path,
            {"rpc_id": "rpc-sym-r", "method": "fs.read", "params": {"path": "escape_link.txt"}},
        )
        assert read_res["ok"] is False
        assert read_res["exit_code"] == 126
        assert "outside workspace" in (read_res["error"] or "")

        write_res = _invoke_rpc_agent(
            tmp_path,
            {
                "rpc_id": "rpc-sym-w",
                "method": "fs.write",
                "params": {"path": "escape_link.txt", "content": "overwritten"},
            },
        )
        assert write_res["ok"] is False
        assert write_res["exit_code"] == 126
        assert outside_file.read_text(encoding="utf-8") == "TOP_SECRET"
    finally:
        if outside_file.exists():
            outside_file.unlink()


def test_exec_shell_timeout_kills_process_group(tmp_path: Path) -> None:
    started = time.perf_counter()
    res = _invoke_rpc_agent(
        tmp_path,
        {
            "rpc_id": "rpc-to",
            "method": "exec.shell",
            "params": {"command": "sleep 60 & sleep 60 & wait"},
            "timeout_s": 0.6,
        },
    )
    elapsed = time.perf_counter() - started
    assert res["ok"] is False
    assert res["timed_out"] is True
    assert res["exit_code"] == 124
    assert elapsed < 5.0


def test_exec_shell_output_flood_is_truncated(tmp_path: Path) -> None:
    res = _invoke_rpc_agent(
        tmp_path,
        {
            "rpc_id": "rpc-flood",
            "method": "exec.shell",
            "params": {
                "command": f"{sys.executable} -c \"print('A' * 200000)\"",
            },
            "timeout_s": 5.0,
        },
    )
    assert res["ok"] is True
    assert res["truncated"] is True
    assert len(res["stdout"].encode("utf-8")) <= 4096


def test_sys_inspect_reports_runtime_and_scrubs_child_secrets(tmp_path: Path) -> None:
    inspect_res = _invoke_rpc_agent(
        tmp_path,
        {"rpc_id": "rpc-ins", "method": "sys.inspect", "params": {}},
    )
    assert inspect_res["ok"] is True
    data = inspect_res["data"]
    assert data["workspace"] == str(tmp_path.resolve())
    assert isinstance(data["env_keys"], list)
    assert data["leaked_sensitive_keys"] == []

    # Even if a sensitive env key somehow existed in agent env, exec.shell strips it.
    shell_res = _invoke_rpc_agent(
        tmp_path,
        {
            "rpc_id": "rpc-env",
            "method": "exec.shell",
            "params": {"command": "env"},
        },
        extra_env={
            "OPENAI_API_KEY": "sk-must-not-leak",
            "CONTROL_PLANE_DB_URL": "postgres://secret",
        },
    )
    assert shell_res["ok"] is True
    assert "sk-must-not-leak" not in shell_res["stdout"]
    assert "CONTROL_PLANE_DB_URL" not in shell_res["stdout"]
