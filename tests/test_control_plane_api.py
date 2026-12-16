"""End-to-end tests for the FastAPI Control Plane Gateway (REST + Resumable SSE + Auth)."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from cleankoda.control_plane import SandboxManagerConfig
from cleankoda.control_plane.api import create_control_plane_app
from cleankoda.llm import LLMService
from cleankoda.main import main
from cleankoda.sandbox import LocalProcessSandboxDriver
from cleankoda.shared import IsolationLevel, SandboxSpec


def test_health_sandbox_lifecycle_policy_403_and_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-control-plane-only-secret")
    app = create_control_plane_app(
        driver=LocalProcessSandboxDriver(),
        manager_config=SandboxManagerConfig(
            warm_pool_size=1,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        ),
        api_token="",
    )

    with TestClient(app) as client:
        # 1. Health probe reports isolation level, pool stats, and masked secret fingerprints
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert health["status"] == "ok"
        assert health["isolation_level"] == IsolationLevel.PROCESS_DEV_ONLY.value
        assert health["pool"]["warm_ready"] == 1
        assert "sk-control-plane-only-secret" not in json.dumps(health)
        assert health["control_plane_secret_fingerprints"]["openai"].startswith("configured(sha256:")

        # 2. Claim warm sandbox directly (HTTP 201)
        claim_resp = client.post("/api/v1/sandboxes", json={"owner": "api-test"})
        assert claim_resp.status_code == 201
        sbx = claim_resp.json()
        sbx_id = sbx["sandbox_id"]
        assert sbx["boot_mode"] == "warm_pool"

        # 3. Write & read file via audited RPC proxy
        write_resp = client.post(
            f"/api/v1/sandboxes/{sbx_id}/files",
            json={"path": "data.txt", "content": "isolated-payload"},
        )
        assert write_resp.status_code == 200
        assert write_resp.json()["ok"] is True

        read_resp = client.get(f"/api/v1/sandboxes/{sbx_id}/file", params={"path": "data.txt"})
        assert read_resp.status_code == 200
        assert read_resp.json()["data"]["content"] == "isolated-payload"

        # 4. Exec shell proves ZERO Control Plane secrets leak into the sandbox
        exec_resp = client.post(
            f"/api/v1/sandboxes/{sbx_id}/exec",
            json={"command": "env"},
        )
        assert exec_resp.status_code == 200
        assert "sk-control-plane-only-secret" not in exec_resp.json()["stdout"]

        # 5. Path traversal & .env access blocked by Control Plane Policy Engine -> HTTP 403!
        trv_resp = client.get(
            f"/api/v1/sandboxes/{sbx_id}/file",
            params={"path": "../../etc/passwd"},
        )
        assert trv_resp.status_code == 403

        env_resp = client.get(
            f"/api/v1/sandboxes/{sbx_id}/file",
            params={"path": ".env"},
        )
        assert env_resp.status_code == 403

        # 6. Inspect proves zero leaked secrets
        inspect_resp = client.get(f"/api/v1/sandboxes/{sbx_id}/inspect")
        assert inspect_resp.status_code == 200
        assert inspect_resp.json()["data"]["leaked_sensitive_keys"] == []

        # 7. Audit trail records both ALLOW and DENY
        audit_resp = client.get("/api/v1/audit", params={"sandbox_id": sbx_id})
        assert audit_resp.status_code == 200
        decisions = {entry["decision"] for entry in audit_resp.json()}
        assert decisions == {"ALLOW", "DENY"}

        # 8. Permanent ephemeral destroy
        destroy_resp = client.post(f"/api/v1/sandboxes/{sbx_id}/destroy")
        assert destroy_resp.status_code == 200
        assert destroy_resp.json()["state"] == "destroyed"


def test_task_submission_resumable_sse_and_artifact_harvesting() -> None:
    class _FakeLLMService(LLMService):
        def __init__(self, app_config, session_state) -> None:
            super().__init__(app_config=app_config, session_state=session_state)
            self._calls = 0

        async def stream_completion(
            self,
            messages,
            tools,
            cancel_event=None,
            initial_delay=10.0,
            max_attempts=10,
            chunks_out=None,
        ):
            self._calls += 1
            if self._calls == 1:
                if chunks_out is not None:
                    chunks_out.append({"turn": 1})
                yield "Writing report.json..."
            else:
                if chunks_out is not None:
                    chunks_out.append({"turn": 2})
                yield "Report generated successfully."

    def _fake_builder(chunks, messages=None):
        if chunks and chunks[0].get("turn") == 1:
            tc = SimpleNamespace(
                id="call_write_report",
                function=SimpleNamespace(
                    name="write_file",
                    arguments=json.dumps(
                        {"path": "report.json", "content": '{"total": 42}\n'}
                    ),
                ),
            )
            msg = SimpleNamespace(
                role="assistant",
                content="Writing report.json...",
                tool_calls=[tc],
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        msg = SimpleNamespace(
            role="assistant",
            content="Report generated successfully.",
            tool_calls=None,
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    app = create_control_plane_app(
        driver=LocalProcessSandboxDriver(),
        manager_config=SandboxManagerConfig(
            warm_pool_size=1,
            reaper_interval_s=60.0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        ),
        llm_service_factory=lambda cfg, st: _FakeLLMService(cfg, st),
        api_token="",
    )

    with patch("cleankoda.agent.stream_chunk_builder", side_effect=_fake_builder):
        with TestClient(app) as client:
            submit_resp = client.post(
                "/api/v1/tasks",
                json={
                    "prompt": "Generate report.json",
                    "seed_files": {"input.txt": "42\n"},
                },
            )
            assert submit_resp.status_code == 202
            body = submit_resp.json()
            task_id = body["task_id"]
            assert body["stream_url"] == f"/api/v1/tasks/{task_id}/stream"

            # Stream full SSE output until task finishes and sandbox is destroyed
            sse_resp = client.get(body["stream_url"])
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]

            full_events = [
                json.loads(line[len("data: ") :])
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            event_types = [ev["event_type"] for ev in full_events]
            assert "sandbox.claimed" in event_types
            assert "tool.started" in event_types
            assert "artifact.harvested" in event_types
            assert "sandbox.destroyed" in event_types

            # Resumable SSE replay via Last-Event-ID header
            resumed_resp = client.get(
                body["stream_url"],
                headers={"Last-Event-ID": "2"},
            )
            assert resumed_resp.status_code == 200
            resumed_seqs = [
                json.loads(line[len("data: ") :])["seq"]
                for line in resumed_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            assert resumed_seqs[0] == 3
            assert resumed_seqs == [ev["seq"] for ev in full_events if ev["seq"] > 2]

            # Authoritative TaskSnapshot confirms harvested artifact & destroyed sandbox
            snap_resp = client.get(f"/api/v1/tasks/{task_id}")
            assert snap_resp.status_code == 200
            snap = snap_resp.json()
            assert snap["status"] == "completed"
            assert snap["sandbox_destroyed"] is True
            assert snap["added_files"] == ["report.json"]
            assert snap["harvested_files"]["report.json"]["content"] == '{"total": 42}\n'


def test_api_bearer_token_enforcement_and_cli_flags() -> None:
    app = create_control_plane_app(
        driver=LocalProcessSandboxDriver(),
        manager_config=SandboxManagerConfig(
            warm_pool_size=0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        ),
        api_token="secret-bearer-123",
    )

    with TestClient(app) as client:
        # /health remains accessible for readiness probes
        assert client.get("/health").status_code == 200
        # /api/v1/* rejects missing or invalid Bearer token with 401
        assert client.get("/api/v1/pool").status_code == 401
        assert (
            client.get("/api/v1/pool", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        # Valid Bearer token succeeds
        ok_resp = client.get(
            "/api/v1/pool",
            headers={"Authorization": "Bearer secret-bearer-123"},
        )
        assert ok_resp.status_code == 200

    # Verify --serve and --remote CLI dispatch hooks
    with patch("cleankoda.main.run_server") as mock_serve:
        main(["--serve", "--host", "0.0.0.0", "--port", "9000"])
        mock_serve.assert_called_once_with(host="0.0.0.0", port=9000)

    with patch("cleankoda.main.run_remote", return_value=0) as mock_remote:
        main(["--remote", "http://127.0.0.1:8000", "-p", "Run tests"])
        mock_remote.assert_called_once_with("http://127.0.0.1:8000", "Run tests")
