"""Unit tests for shared Control Plane <-> Sandbox protocol and model schemas."""

from pathlib import Path

from pydantic import ValidationError
import pytest

from cleankoda.shared import (
    DEFAULT_CPU_LIMIT,
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_PIDS_LIMIT,
    DEFAULT_RPC_TIMEOUT_S,
    IsolationLevel,
    MAX_RPC_TIMEOUT_S,
    MIN_RPC_TIMEOUT_S,
    NetworkPolicy,
    RpcMethod,
    RpcRequest,
    RpcResponse,
    SandboxHandle,
    SandboxSpec,
    SandboxState,
)


def test_rpc_request_defaults_and_roundtrip() -> None:
    req = RpcRequest(method=RpcMethod.FS_READ, params={"path": "README.md"})
    assert req.rpc_id.startswith("rpc-")
    assert req.timeout_s == DEFAULT_RPC_TIMEOUT_S

    serialized = req.model_dump_json()
    restored = RpcRequest.model_validate_json(serialized)
    assert restored == req


def test_rpc_request_rejects_out_of_bounds_timeout() -> None:
    with pytest.raises(ValidationError):
        RpcRequest(method=RpcMethod.EXEC_SHELL, timeout_s=MIN_RPC_TIMEOUT_S - 0.1)

    with pytest.raises(ValidationError):
        RpcRequest(method=RpcMethod.EXEC_SHELL, timeout_s=MAX_RPC_TIMEOUT_S + 1.0)


def test_rpc_response_roundtrip() -> None:
    resp = RpcResponse(
        rpc_id="rpc-123",
        method=RpcMethod.EXEC_SHELL,
        ok=True,
        exit_code=0,
        stdout="ok\n",
        stderr="",
        data={"hint": "value"},
        truncated=False,
        timed_out=False,
        duration_ms=12.5,
    )
    restored = RpcResponse.model_validate_json(resp.model_dump_json())
    assert restored == resp


def test_sandbox_spec_defaults_are_hardened() -> None:
    spec = SandboxSpec(image_id="cleankoda-sandbox:local")
    assert spec.network_policy == NetworkPolicy.NONE
    assert spec.read_only_rootfs is True
    assert spec.ephemeral_workspace is True
    assert spec.memory_limit == DEFAULT_MEMORY_LIMIT
    assert spec.cpu_limit == DEFAULT_CPU_LIMIT
    assert spec.pids_limit == DEFAULT_PIDS_LIMIT
    assert spec.host_workspace_path is None


def test_sandbox_handle_models_isolation_and_state() -> None:
    handle = SandboxHandle(
        sandbox_id="sbx-abc123",
        backend="docker",
        isolation_level=IsolationLevel.HARDENED_DOCKER,
        state=SandboxState.ASSIGNED,
        image_id="cleankoda-sandbox:local",
        network_policy=NetworkPolicy.NONE,
        runtime_ref="container-deadbeef",
    )
    assert handle.isolation_level == IsolationLevel.HARDENED_DOCKER
    assert handle.state == SandboxState.ASSIGNED
    assert handle.workspace_path == "/workspace"


def test_sandbox_spec_accepts_explicit_host_workspace() -> None:
    spec = SandboxSpec(
        image_id="cleankoda-sandbox:local",
        ephemeral_workspace=False,
        host_workspace_path=Path("/tmp/project"),
    )
    assert spec.ephemeral_workspace is False
    assert spec.host_workspace_path == Path("/tmp/project")
