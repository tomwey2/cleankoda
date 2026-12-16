# Remote Execution Gateway & API Reference

`cleankoda` can run as a standalone **Control Plane HTTP + Resumable SSE Gateway** (`cleankoda --serve`), decoupling thin CLI/web clients from isolated sandbox execution fleets.

---

## End-to-End Remote Execution Lifecycle

```mermaid
sequenceDiagram
    autonumber
    actor Client as CLI / HTTP Client
    participant API as Control Plane Gateway
    participant Mgr as SandboxLifecycleManager
    participant Pol as PolicyEngine & AuditLog
    participant Sbx as Ephemeral Sandbox (rpc_agent.py)

    Client->>API: POST /api/v1/tasks (prompt, seed_files)
    API-->>Client: 202 Accepted (task_id, stream_url)
    Client->>API: GET /api/v1/tasks/{id}/stream (SSE + Last-Event-ID)

    API->>Mgr: claim_sandbox(owner=task_id)
    Mgr-->>API: sbx-id (warm_pool or cold_start) + async replenish
    API-->>Client: SSE: sandbox.claimed

    API->>Pol: Evaluate fs.write for seed files
    Pol->>Sbx: Typed JSON-RPC fs.write (zero secrets)
    Sbx-->>API: ok (bytes_written)

    loop ReAct Reasoning & Acting Loop (Control Plane holds LLM keys)
        API-->>Client: SSE: agent.thought + tool.started
        API->>Pol: Evaluate tool RPC (fs.* / exec.shell)
        alt Policy Violation (e.g. .env or ../)
            Pol-->>API: DENY (exit_code=126) + AuditLog entry
            API-->>Client: SSE: policy.denied
        else Allowed
            Pol->>Sbx: Typed JSON-RPC over stdin/stdout or vsock
            Sbx-->>API: RpcResponse (exit_code, bounded stdout/stderr)
            Pol-->>Pol: Record ALLOW + duration_ms in AuditLog
            API-->>Client: SSE: tool.completed
        end
    end

    API->>Sbx: Harvest modified/added files (fs.glob + fs.read)
    Sbx-->>API: Validated files + unified diff
    API-->>Client: SSE: artifact.harvested

    API->>Mgr: destroy_sandbox(sbx-id) [NEVER RECYCLED]
    Mgr->>Sbx: Hard terminate (docker rm -f / terminate_vm)
    API-->>Client: SSE: sandbox.destroyed + task.completed
```

---

## 1. Starting the Control Plane Server

### Prerequisites
1. Build the hardened sandbox image (recommended for Docker / gVisor / Kata backends):
   ```bash
   docker build -f src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile \
     -t cleankoda-sandbox:local src/cleankoda/sandbox/
   ```
2. Configure your LLM provider API key via `cleankoda` (`/provider`) or environment variables (e.g., `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `MISTRAL_API_KEY`, `GEMINI_API_KEY`). Secrets stay strictly inside the Control Plane process and are **never** injected into sandboxes.

### Launching the Gateway

```bash
# Recommended: hardened Docker backend + Bearer token auth + Warm Pool of 2
CLEANKODA_API_TOKEN="change-me-strong-token" \
SANDBOX_BACKEND="docker" \
CLEANKODA_WARM_POOL_SIZE="2" \
uv run cleankoda --serve --host 127.0.0.1 --port 8000

# Local dev mode without Docker (explicitly flagged PROCESS_DEV_ONLY in /health)
SANDBOX_BACKEND="local_process" \
uv run cleankoda --serve --host 127.0.0.1 --port 8000
```

### Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SANDBOX_BACKEND` | `auto` | Driver backend: `auto`, `docker`, `gvisor`, `kata`, or `local_process`. Explicit container backends fail closed if Docker is unavailable. |
| `CLEANKODA_API_TOKEN` | *(unset)* | When set, enforces `Authorization: Bearer <token>` on all `/api/v1/*` endpoints (constant-time check; `/health` remains open for readiness probes). |
| `CLEANKODA_WARM_POOL_SIZE` | `2` (server) / `0` (CLI) | Number of clean sandboxes pre-booted in `WARM_IDLE` for millisecond session claims. |
| `CLEANKODA_STATE_DIR` | `~/.local/share/cleankoda` | Root directory for isolated Control Plane storage (memory, plans, audit logs). |
| `CLEANKODA_CONFIG_DIR` | `~/.config/cleankoda` | Directory holding `config.json`. |

---

## 2. Connecting with the Remote CLI Client

```bash
CLEANKODA_API_TOKEN="change-me-strong-token" \
uv run cleankoda --remote http://127.0.0.1:8000 -p "Write unit tests for calculator.py"
```

The CLI submits the task (`POST /api/v1/tasks`) and streams live SSE events (`agent.thought`, `tool.started`, `policy.denied`, `artifact.harvested`, `sandbox.destroyed`) directly to your terminal.

Programmatic Python callers can use `RemoteControlPlaneClient` (`src/cleankoda/control_plane/remote_client.py`):

```python
from cleankoda.control_plane import RemoteControlPlaneClient

client = RemoteControlPlaneClient("http://127.0.0.1:8000", api_token="change-me-strong-token")
submitted = await client.submit_task(
    prompt="Fix the bug in app.py and verify with pytest",
    seed_files={"app.py": "def add(a, b):\n    return a - b\n"},
)
async for event in client.stream_task_events(submitted["task_id"], after_seq=0):
    print(event.seq, event.event_type, event.data)
snapshot = await client.get_task(submitted["task_id"])
print(snapshot.unified_diff)
```

---

## 3. HTTP & Resumable SSE API Reference

### Health & Telemetry

| Method & Path | Status | Description |
| :--- | :--- | :--- |
| `GET /health` | `200` | Readiness probe reporting `backend`, `isolation_level`, `network_policy`, TTL limits, masked SHA-256 secret fingerprints (never raw keys), and live `pool` stats. |
| `GET /api/v1/pool` | `200` | Live `PoolStats` (`warm_ready`, `active_assigned`, `warm_claims`, `cold_boots`, `avg_warm_claim_ms`, `avg_cold_boot_ms`, `reaped_idle`, `reaped_expired`, `orphans_cleaned`). |
| `GET /api/v1/audit` | `200` | Recent `AuditEntry` records (`?limit=50&sandbox_id=...`). |

### Autonomous Agent Tasks (REST + Resumable SSE)

| Method & Path | Status | Description |
| :--- | :--- | :--- |
| `POST /api/v1/tasks` | `202` | Submit a background coding task (`prompt`, optional `seed_files`, `provider`, `model`, `max_tool_iterations`). Returns `task_id`, `status`, and `stream_url`. |
| `GET /api/v1/tasks` | `200` | List recent `TaskSnapshot` objects (newest first, `?limit=50`). |
| `GET /api/v1/tasks/{task_id}` | `200` | Authoritative `TaskSnapshot` including `status`, `sandbox_boot_mode`, `sandbox_destroyed`, `output_text`, `harvested_files`, `added_files`, `modified_files`, `deleted_files`, and `unified_diff`. |
| `POST /api/v1/tasks/{task_id}/cancel` | `200` | Request cooperative cancellation of a running task. |
| `GET /api/v1/tasks/{task_id}/stream` | `200` | **Resumable SSE** stream (`text/event-stream`). Resume seamlessly after disconnect via `?after_seq=N` or the standard HTTP `Last-Event-ID: N` header. |

### Direct Sandbox Lifecycle & Audited RPC Proxy

| Method & Path | Status | Description |
| :--- | :--- | :--- |
| `POST /api/v1/sandboxes` | `201` | Manually claim a clean ephemeral sandbox from the Warm Pool (`{"owner": "...", "image_id": "..."}`). |
| `GET /api/v1/sandboxes` | `200` | List active assigned and warm-idle sandboxes (`?include_destroyed=true` includes teardown history). |
| `GET /api/v1/sandboxes/{sandbox_id}` | `200` | Inspect lifecycle state, boot mode, TTL expiry, and RPC count. |
| `POST /api/v1/sandboxes/{sandbox_id}/exec` | `200` / `403` | Execute a shell command via `exec.shell` (`{"command": "...", "timeout_s": 30}`). Returns `HTTP 403` on Policy `DENY`. |
| `GET /api/v1/sandboxes/{sandbox_id}/files` | `200` / `403` | List workspace entries via `fs.list` (`?path=.`). |
| `GET /api/v1/sandboxes/{sandbox_id}/file` | `200` / `403` | Read a workspace file via `fs.read` (`?path=src/app.py`). Returns `HTTP 403` on path traversal or `.env` access. |
| `POST /api/v1/sandboxes/{sandbox_id}/files` | `200` / `403` | Write a workspace file via `fs.write` (`{"path": "...", "content": "..."}`). |
| `GET /api/v1/sandboxes/{sandbox_id}/inspect` | `200` | Run `sys.inspect` inside the sandbox to verify UID, read-only rootfs, and zero leaked secrets. |
| `POST /api/v1/sandboxes/{sandbox_id}/destroy` | `200` | Permanently destroy an ephemeral sandbox (also supports `DELETE /api/v1/sandboxes/{sandbox_id}`). |

---

## 4. `curl` Quickstart Examples

```bash
# 1. Check health & isolation boundary
curl -s http://127.0.0.1:8000/health | jq '{isolation_level, network_policy, pool}'

# 2. Submit a coding task and stream Resumable SSE events
TASK_ID=$(curl -s -X POST http://127.0.0.1:8000/api/v1/tasks \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Create hello.py and run it", "seed_files": {"README.md": "demo"}}' \
  | jq -r .task_id)

curl -N "http://127.0.0.1:8000/api/v1/tasks/${TASK_ID}/stream"

# Resume from sequence 3 after reconnect
curl -N -H "Last-Event-ID: 3" "http://127.0.0.1:8000/api/v1/tasks/${TASK_ID}/stream"

# 3. Inspect harvested artifacts after ephemeral teardown
curl -s "http://127.0.0.1:8000/api/v1/tasks/${TASK_ID}" \
  | jq '{status, sandbox_destroyed, added_files, modified_files}'

# 4. Verify Policy Engine blocks path traversal with HTTP 403
SBX_ID=$(curl -s -X POST http://127.0.0.1:8000/api/v1/sandboxes \
  -H "Content-Type: application/json" -d '{"owner": "audit-demo"}' | jq -r .sandbox_id)

curl -i -s "http://127.0.0.1:8000/api/v1/sandboxes/${SBX_ID}/file?path=../../etc/passwd"
curl -s -X POST "http://127.0.0.1:8000/api/v1/sandboxes/${SBX_ID}/destroy" | jq '{sandbox_id, state}'
```

---

## 5. Plugging In a Firecracker / E2B / Modal MicroVM Backend

To run `cleankoda` on hardware-virtualized MicroVMs without changing the Control Plane, Policy Engine, or FastAPI gateway, implement the 4-method `MicroVMTransport` protocol (`src/cleankoda/sandbox/drivers/microvm_driver.py`) and pass `MicroVMSandboxDriver` to `create_control_plane_app()`:

```python
from cleankoda.control_plane.api import create_control_plane_app
from cleankoda.sandbox import MicroVMSandboxDriver

driver = MicroVMSandboxDriver(transport=my_firecracker_vsock_transport, backend_name="firecracker")
app = create_control_plane_app(driver=driver)
```
