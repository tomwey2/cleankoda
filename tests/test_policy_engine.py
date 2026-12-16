"""Unit tests for Control Plane PolicyEngine and AuditLog."""

import json
from pathlib import Path

import pytest

from cleankoda.control_plane import (
    AuditLog,
    PolicyConfig,
    PolicyEngine,
    PolicyViolationError,
)
from cleankoda.shared import AuditDecision, RpcMethod, RpcRequest, RpcResponse


def test_policy_blocks_path_traversal_and_absolute_paths() -> None:
    engine = PolicyEngine()

    for bad_path in ("../../etc/passwd", "../secret.txt", "/etc/passwd", "~/id_rsa"):
        req = RpcRequest(method=RpcMethod.FS_READ, params={"path": bad_path})
        with pytest.raises(PolicyViolationError):
            engine.evaluate("sbx-1", req)

    summary = engine.audit_log.summary()
    assert summary["deny"] == 4
    assert summary["allow"] == 0


def test_policy_blocks_dotenv_secrets_but_allows_templates() -> None:
    engine = PolicyEngine()

    for secret_path in (".env", ".env.local", ".env.production", "sub/.env.secret"):
        req = RpcRequest(method=RpcMethod.FS_READ, params={"path": secret_path})
        with pytest.raises(PolicyViolationError):
            engine.evaluate("sbx-env", req)

    for template_path in (".env.example", ".env.template", ".env.dist", "sub/.env.example"):
        req = RpcRequest(method=RpcMethod.FS_READ, params={"path": template_path})
        engine.evaluate("sbx-env", req)


def test_policy_blocks_git_hook_and_config_writes() -> None:
    engine = PolicyEngine()

    for protected in (".git/hooks/pre-commit", ".git/config"):
        req = RpcRequest(
            method=RpcMethod.FS_WRITE,
            params={"path": protected, "content": "#!/bin/sh\necho pwned"},
        )
        with pytest.raises(PolicyViolationError):
            engine.evaluate("sbx-git", req)


def test_policy_blocks_oversized_write_and_tight_timeout_and_quota() -> None:
    cfg = PolicyConfig(
        max_rpc_calls_per_session=2,
        max_file_bytes=16,
        min_timeout_s=1.0,
        max_timeout_s=10.0,
    )
    engine = PolicyEngine(config=cfg)

    with pytest.raises(PolicyViolationError):
        engine.evaluate(
            "sbx-q",
            RpcRequest(method=RpcMethod.FS_WRITE, params={"path": "a.txt", "content": "X" * 32}),
        )

    with pytest.raises(PolicyViolationError):
        engine.evaluate(
            "sbx-q",
            RpcRequest(method=RpcMethod.EXEC_SHELL, params={"command": "echo hi"}, timeout_s=20.0),
        )

    # Consume the 2 allowed RPC quota slots
    engine.evaluate("sbx-q", RpcRequest(method=RpcMethod.SYS_INSPECT, timeout_s=2.0))
    engine.evaluate("sbx-q", RpcRequest(method=RpcMethod.SYS_INSPECT, timeout_s=2.0))

    # Third call exceeds session quota
    with pytest.raises(PolicyViolationError) as exc_info:
        engine.evaluate("sbx-q", RpcRequest(method=RpcMethod.SYS_INSPECT, timeout_s=2.0))
    assert "quota" in exc_info.value.reason.lower()


def test_policy_blocks_dangerous_shell_commands() -> None:
    engine = PolicyEngine()

    for cmd in ("cat /etc/passwd", "ls /proc/self", "cd ../../ && ls"):
        req = RpcRequest(method=RpcMethod.EXEC_SHELL, params={"command": cmd})
        with pytest.raises(PolicyViolationError):
            engine.evaluate("sbx-sh", req)


def test_audit_log_persists_jsonl_and_records_allow_results(tmp_path: Path) -> None:
    log_file = tmp_path / "audit.jsonl"
    audit_log = AuditLog(log_file=log_file)
    engine = PolicyEngine(audit_log=audit_log)

    req = RpcRequest(rpc_id="rpc-ok-1", method=RpcMethod.FS_LIST, params={"path": "."})
    engine.evaluate("sbx-log", req)
    resp = RpcResponse(
        rpc_id="rpc-ok-1",
        method=RpcMethod.FS_LIST,
        ok=True,
        exit_code=0,
        duration_ms=4.2,
    )
    engine.record_result("sbx-log", req, resp)

    entries = audit_log.list_entries()
    assert len(entries) == 1
    assert entries[0].decision == AuditDecision.ALLOW
    assert entries[0].duration_ms == 4.2
    assert log_file.is_file()

    persisted = json.loads(log_file.read_text(encoding="utf-8").splitlines()[0])
    assert persisted["rpc_id"] == "rpc-ok-1"
    assert persisted["decision"] == "ALLOW"
