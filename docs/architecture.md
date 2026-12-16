# System Architecture — Control Plane + MicroVM Sandbox

`cleankoda` implements the **Control Plane + MicroVM Sandbox** architecture pattern to establish a hard trust boundary between **trusted AI orchestration** (holding secrets, LLM credentials, policy enforcement, and session state) and **untrusted code execution** (running model-generated shell commands and filesystem operations inside hardened, ephemeral sandboxes).

The same architecture powers all four operating modes:
- **Interactive TUI (`cleankoda` / `cleankoda --tui`)**
- **Local Headless CLI (`cleankoda -p "..."` / `--headless`)**
- **Remote Control Plane Server (`cleankoda --serve`)**
- **Remote Thin Client (`cleankoda --remote http://host:8000 -p "..."`)**

---

## High-Level System Topology

```mermaid
flowchart LR
    subgraph Clients["Clients (Decoupled Consumers)"]
        TUI["TUI Client (prompt-toolkit)"]
        CLI["Headless / Remote CLI"]
        HTTP["External HTTP / SSE Clients"]
    end

    subgraph CP["Trusted Control Plane (Secrets, LLM, Policy, Lifecycle)"]
        API["FastAPI Gateway (REST + Resumable SSE)"]
        RUNNER["ControlPlaneTaskRunner & TaskEventHub"]
        AGENT["Agent Orchestrator (ReAct / run_events)"]
        LLM["LLMService (LiteLLM) & CredentialsStore"]
        POL["PolicyEngine & Immutable AuditLog"]
        MGR["SandboxLifecycleManager (Warm Pool & TTL Reaper)"]
        SYNC["WorkspaceSync (Secret-Filtered Seed & Harvest)"]
        STORE[("Isolated ControlPlaneStorage (~/.local/share/cleankoda)")]
    end

    subgraph DP["Untrusted Data Plane (ZERO Control Plane Secrets)"]
        SBX["Assigned Ephemeral Sandbox (MicroVM / gVisor / Hardened Docker)"]
        RPC["rpc_agent.py (Zero-Dependency stdin/stdout JSON-RPC)"]
        WP["Warm Pool (Clean Pre-Booted Sandboxes)"]
    end

    TUI --> AGENT
    CLI --> API
    HTTP --> API
    API --> RUNNER
    RUNNER --> AGENT
    AGENT --> LLM
    AGENT --> POL
    POL -- "ALLOW (Audited) / DENY (403)" --> MGR
    MGR == "Typed JSON-RPC Boundary (stdin/stdout / vsock)" ==> RPC
    RPC --> SBX
    MGR -. "Pre-warm & Replenish" .-> WP
    MGR -. "Hard Destroy (Never Recycle)" .-> SBX
    SYNC --> MGR
    AGENT --> STORE
    POL --> STORE
```

---

## Package & Module Layout

The package structure under `src/cleankoda/` enforces a **strict acyclic dependency graph (DAG)** across planes:

```text
shared/  <--  sandbox/drivers/  <--  control_plane/ (core)  <--  agent.py  <--  control_plane/task_runner.py & api/
```

| Package / Module | Plane | Responsibility |
| :--- | :--- | :--- |
| `src/cleankoda/shared/limits.py` | Shared Contract | Hard resource caps (RAM, CPU, PIDs, timeouts, byte limits, warm pool & TTL defaults, management labels). |
| `src/cleankoda/shared/protocol.py` | Shared Contract | `RpcMethod` (`fs.read`, `fs.write`, `fs.list`, `fs.glob`, `exec.shell`, `sys.inspect`), `RpcRequest`, `RpcResponse`. |
| `src/cleankoda/shared/models.py` | Shared Contract | `IsolationLevel`, `NetworkPolicy`, `SandboxState`, `SandboxSpec`, `SandboxHandle`, `SandboxSummary`, `PoolStats`, `AuditDecision`, `AuditEntry`, `SeedReport`, `HarvestResult`, `TaskStatus`, `TaskSnapshot`. |
| `src/cleankoda/shared/events.py` | Shared Contract | `AgentEventType` and `AgentEvent` with monotonic `seq` and `to_sse()` serialization. |
| `src/cleankoda/control_plane/policy.py` | Control Plane | Pre-execution `PolicyEngine`, `PolicyConfig`, `PolicyViolationError`, and ring-buffered + JSONL `AuditLog`. |
| `src/cleankoda/control_plane/sandbox_manager.py` | Control Plane | `SandboxLifecycleManager`: warm pool pre-booting, sub-10ms session claim, per-sandbox serialized RPC proxy, idle/max TTL reaper, orphan sweeper, and never-recycle teardown. |
| `src/cleankoda/control_plane/workspace_sync.py` | Control Plane | `WorkspaceSyncFilter`, `seed_workspace`, `harvest_workspace_changes`, and opt-in `apply_harvested_changes`. |
| `src/cleankoda/control_plane/storage.py` | Control Plane | `ControlPlaneStorage`: project-scoped state strictly outside any sandbox workspace. |
| `src/cleankoda/control_plane/session.py` | Control Plane | `SessionContext`: isolated per-session bundle (`AppConfig`, `SessionState`, `Memory`, `Sandbox`, `ControlPlaneStorage`). |
| `src/cleankoda/control_plane/event_hub.py` | Control Plane | `TaskEventHub`: multi-subscriber event fan-out with lossless `after_seq` (`Last-Event-ID`) replay. |
| `src/cleankoda/control_plane/task_runner.py` | Control Plane | `ControlPlaneTaskRunner`: executes autonomous background tasks (Claim -> Seed -> Run -> Harvest -> Destroy). |
| `src/cleankoda/control_plane/api/app.py` | Control Plane (API) | FastAPI Control Plane Gateway exposing REST + Resumable SSE endpoints and optional Bearer authentication. |
| `src/cleankoda/control_plane/remote_client.py` | Client | `RemoteControlPlaneClient`: async HTTP + SSE client for `--remote` execution. |
| `src/cleankoda/agent.py` | Control Plane | ReAct `Agent` orchestrator emitting structured `AgentEvent` streams via `run_events()` (with backward-compatible `run()` projection). |
| `src/cleankoda/tools/*.py` | Control Plane | Thin RPC proxy tools (`ReadFile`, `WriteFile`, `ListDir`, `Glob`, `Bash`) — **zero direct host filesystem I/O**. |
| `src/cleankoda/sandbox/rpc_agent.py` | Data Plane (In-Sandbox) | Zero-dependency stdlib JSON-RPC daemon running inside the sandbox over `stdin`/`stdout`. |
| `src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile` | Data Plane (Image) | Parameterizable hardened non-root image (`UID/GID 1000`, immutable `/opt/sandbox/rpc_agent.py` `chmod 555`). |
| `src/cleankoda/sandbox/drivers/` | Boundary (Drivers) | Pluggable `SandboxDriver` ABC: `DockerSandboxDriver` (Docker / gVisor / Kata), `MicroVMSandboxDriver` (`MicroVMTransport`), `LocalProcessSandboxDriver` (`PROCESS_DEV_ONLY`), and `select_sandbox_driver` factory. |
| `src/cleankoda/sandbox/sandbox.py` | Control Plane Facade | Local CLI/TUI facade bridging `SandboxDriver` / `SandboxLifecycleManager`, `PolicyEngine`, and fail-closed `UnavailableEnvironment`. |
| `src/cleankoda/tui.py` & `main.py` & `commands/` | Clients | Decoupled terminal UI, slash-command registry (`/audit`, `/sandbox inspect`, `/sandbox pool`, `/plan`, `/execute`, etc.), and CLI modes. |

---

## Local TUI / CLI Execution Flow (Example)

The diagram below traces a typical local interactive session where the user asks `cleankoda` to fix a bug in `calc.py` and verify it with `pytest`. Even in local TUI/CLI mode, every tool crosses the policy-gated JSON-RPC boundary into the sandbox while LLM secrets and conversation memory stay strictly inside the Control Plane.

```mermaid
sequenceDiagram
    autonumber
    actor User as Developer (TUI / CLI)
    participant TUI as TUI / Headless Client
    participant Agent as Control Plane (Agent + LLMService)
    participant Pol as PolicyEngine & AuditLog
    participant Sbx as Sandbox (Driver + rpc_agent.py)
    participant Store as ControlPlaneStorage

    User->>TUI: "Fix the bug in calc.py and run pytest"
    TUI->>Store: Persist user message (memory.json)
    TUI->>Agent: agent.run_events()

    Agent->>Agent: Stream completion via LiteLLM (uses Control Plane API key)
    Agent-->>TUI: Event: agent.thought ("Checking calc.py...")

    Agent-->>TUI: Event: tool.started (read_file("calc.py"))
    Agent->>Pol: Evaluate RPC fs.read ("calc.py")
    alt Policy Violation (e.g., ".env" or "../../etc/passwd")
        Pol-->>Agent: DENY (exit_code=126) + record AuditLog
        Agent-->>TUI: Event: policy.denied
    else Allowed
        Pol->>Sbx: JSON-RPC fs.read over stdin/stdout (zero secrets)
        Sbx-->>Agent: RpcResponse (calc.py contents)
        Pol-->>Pol: Record ALLOW + duration_ms in audit.jsonl
        Agent-->>TUI: Event: tool.completed
    end

    Agent->>Agent: Next LLM turn proposes patch & test run
    Agent-->>TUI: Event: tool.started (write_file("calc.py"))
    Agent->>Pol: Evaluate RPC fs.write ("calc.py")
    Pol->>Sbx: JSON-RPC fs.write (path-confined inside /workspace)
    Sbx-->>Agent: RpcResponse (ok, bytes_written)
    Agent-->>TUI: Event: tool.completed

    Agent-->>TUI: Event: tool.started (bash("pytest"))
    Agent->>Pol: Evaluate RPC exec.shell ("pytest")
    Pol->>Sbx: JSON-RPC exec.shell (air-gapped, os.killpg timeout, byte-capped)
    Sbx-->>Agent: RpcResponse (exit_code=0, stdout="1 passed")
    Agent-->>TUI: Event: tool.completed

    Agent->>Store: Persist assistant reply + token/cost usage (memory.json)
    Agent-->>TUI: Event: agent.thought ("Fixed calc.py, pytest passed.") + task.completed
    TUI-->>User: Render formatted response & update status bar
```

---

## Multi-Session Isolation & Separated Control Plane Storage

### Zero Global Singleton Coupling in Remote Sessions
- `SessionState` (`src/cleankoda/state.py`) provides full instance methods (`set_activity`, `set_status`, `clear_status`, `set_active_issue`, `get_allowed_commands`).
- `SessionContext.create(...)` bundles isolated `AppConfig`, `SessionState`, `Memory`, `Sandbox`, and `ControlPlaneStorage` per session.
- `Agent` and `LLMService` accept injected `session_state` and `app_config` instances, enabling multiple concurrent remote tasks with distinct models, issues, and workspaces without interfering with one another.

### Control Plane Storage Outside the Sandbox Workspace
Trusted Control Plane artifacts are **never stored inside the sandbox-accessible workspace**. Instead, `ControlPlaneStorage.for_workspace(workspace)` maps every project deterministically to:

```text
~/.local/share/cleankoda/projects/<workspace-slug>-<sha256-12>/
├── memory.json          # Active conversation history, tokens & USD cost
├── conversations/       # Archived conversations created by /clear
├── plans/               # TDD implementation plans created by /plan
└── audit.jsonl          # Append-only Control Plane RPC audit log
```

Override the state root via `CLEANKODA_STATE_DIR` (used automatically in tests to isolate state).

---

## Related Documentation
- [Security Model, Policy Engine & Sandbox Drivers](./security-and-sandbox.md) (including [Architectural Design Decisions](./security-and-sandbox.md#6-architectural-design-decisions) on polyglot `rpc_agent` packaging and `--network=none` egress strategy)
- [Remote Execution Gateway & API Reference](./remote-execution.md)
