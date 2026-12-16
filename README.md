# cleankoda

`cleankoda` is an AI coding agent for clean code software development built on the **Control Plane + MicroVM Sandbox** architecture pattern. It runs both locally (interactive TUI & Headless CLI) and as a **Remote Execution Control Plane Gateway** (FastAPI + Resumable SSE), enforcing a hard trust boundary between trusted orchestration/secrets and untrusted code execution.

### Show Case
![Show Case](./cleankoda-showcase.gif)

---

## Documentation

Detailed architectural and operational guides live in [`docs/`](./docs/):

- **[System Architecture (`docs/architecture.md`)](./docs/architecture.md)** — Control Plane vs. Data Plane topology, module layout, local TUI/CLI execution sequence, multi-session isolation, and isolated Control Plane storage.
- **[Security Model & Sandbox Drivers (`docs/security-and-sandbox.md`)](./docs/security-and-sandbox.md)** — Isolation levels (`MICROVM`, `GVISOR_KATA`, `HARDENED_DOCKER`, `PROCESS_DEV_ONLY`), hardened container flags, `rpc_agent.py`, `PolicyEngine` + `AuditLog`, and secret-filtered `WorkspaceSync`.
- **[Remote Execution & API Reference (`docs/remote-execution.md`)](./docs/remote-execution.md)** — End-to-end remote execution lifecycle sequence, running `cleankoda --serve`, connecting via `--remote`, full REST + Resumable SSE endpoint reference, Bearer token auth, and plugging in Firecracker/E2B/Modal MicroVMs.

---

## Features

- **Control Plane + MicroVM Sandbox Architecture**: Strict trust boundary separating LLM credentials, policy enforcement, and session state (Control Plane) from untrusted code execution (Data Plane). Every tool (`read_file`, `write_file`, `list_dir`, `glob`, `bash`) crosses a typed JSON-RPC boundary (`rpc_agent.py` over `stdin`/`stdout` or MicroVM `vsock`) with **zero direct host filesystem access** in tools.
- **Pluggable Isolation Drivers & Hardened Containers**: Supports hardened Docker containers (`--network=none`, `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, `pids_limit`, `memswap_limit`, non-root UID/GID `1000`, `tmpfs`, orphan cleanup), gVisor (`runsc`) / Kata Containers, a pluggable `MicroVMSandboxDriver` (`MicroVMTransport` for Firecracker / E2B / Modal / Fly), and an explicitly marked dev-only local process driver (`PROCESS_DEV_ONLY`) with scrubbed environments and `os.killpg` timeout kills. **Fail-closed by default** — Docker failures never silently fall back to host execution.
- **Pre-Execution Policy Engine & Audit Trail (`/audit`)**: Evaluates every RPC before it enters the sandbox — blocking path traversal (`..`, absolute paths), `.env*` secret access (while allowing `.env.example`), `.git/hooks` & `.git/config` writes, oversized payloads, out-of-bounds timeouts, dangerous shell patterns, and exceeded RPC quotas. Records immutable `ALLOW`/`DENY` entries in memory and append-only `audit.jsonl`.
- **Warm Pool, Never-Recycle Ephemerality & Secret-Filtered Workspace Sync**: `SandboxLifecycleManager` pre-boots clean sandboxes for sub-10ms session claims, runs background idle/max TTL reaping and crash orphan sweeping, and permanently destroys tainted sandboxes (never recycling across sessions). `WorkspaceSync` seeds repositories without secrets (`.env*`, `*.key`, `*.pem`, `.git/config`) and harvests validated diffs/artifacts before teardown.
- **Remote Execution Gateway (`--serve` & `--remote`)**: Built-in FastAPI Control Plane server exposing REST + **Resumable SSE** (`?after_seq` / `Last-Event-ID`), optional Bearer-token authentication (`CLEANKODA_API_TOKEN`), masked secret fingerprints on `/health`, and a thin async `RemoteControlPlaneClient`.
- **Multi-Provider LLM Support (LiteLLM)**: Switch seamlessly between **Mistral**, **OpenAI**, **Anthropic**, **Ollama**, **Google Gemini**, and custom OpenAI-compatible endpoints with automatic cold-start exponential backoff.
- **Interactive TUI & Reactive Session State**: Rich terminal interface powered by `prompt-toolkit` with scrollable `conversation_area`, structured event rendering, and a reactive status bar showing activity state, model, live sandbox `IsolationLevel` (`hardened` vs. `⚠ DEV-ONLY PROCESS` vs. `✖ UNAVAILABLE (fail-closed)`), token usage (including cached tokens), and USD cost.
- **Isolated Control Plane Storage**: Active memory (`memory.json`), conversation archives (`conversations/`), TDD plans (`plans/`), and RPC audit logs (`audit.jsonl`) are stored strictly outside the project workspace under `~/.local/share/cleankoda/projects/<slug>-<hash>/` (overridable via `CLEANKODA_STATE_DIR`).
- **TDD Implementation Planning & HITL Execution (`/plan`, `/execute`, `/abort`)**: Create structured TDD plans and execute them step-by-step with atomic checkbox tracking (`- [ ]` -> `- [x]`) and Human-in-the-Loop review checkpoints (`REVIEWING_PLAN` and `REVIEWING_CODE`).
- **Issue Tracking Integration (`/issue`)**: Bind active ITS tickets and user stories via MCP directly into the system prompt context.
- **Secure Credentials Store (`/provider`)**: Provider API keys stored with `0o600` permissions in `~/.config/cleankoda/credentials.json`, isolated strictly within the Control Plane.

---

## Tech Stack

- **Python** (`>= 3.11`) & **[uv](https://docs.astral.sh/uv/)**
- **[FastAPI](https://fastapi.tiangolo.com/)**, **[Uvicorn](https://www.uvicorn.org/)**, and **[HTTPX](https://www.python-httpx.org/)**: Remote Control Plane REST + Resumable SSE Gateway and async remote client.
- **[LiteLLM](https://github.com/BerriAI/litellm)**: Multi-provider LLM streaming, tool calling, and token/cost tracking.
- **[Docker SDK for Python](https://docker-py.readthedocs.io/)**: Hardened Docker, gVisor (`runsc`), and Kata Containers lifecycle management.
- **[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)**: Issue Tracking System tool bridge.
- **[Prompt Toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit)** & **[Rich](https://github.com/Textualize/rich)**: Terminal User Interface (TUI), modals, and styling.
- **[Pydantic](https://docs.pydantic.dev/)**: Shared RPC protocol, event, audit, and lifecycle schemas.

---

## Getting Started

### Prerequisites

- **Python**: `>= 3.11`
- **Package Manager**: [`uv`](https://docs.astral.sh/uv)
- **API Key(s)**: An API key for your chosen provider (OpenAI, Anthropic, Mistral, Google Gemini, OpenRouter) or a local [Ollama](https://ollama.com/) instance.
- **Docker** *(recommended)*: Required for hardened air-gapped container / gVisor / Kata sandbox isolation.

### Installation

```bash
uv tool install .
```

Optional — build the hardened local sandbox image (`cleankoda-sandbox:local`):

```bash
docker build -f src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile \
  -t cleankoda-sandbox:local src/cleankoda/sandbox/
```

---

## Usage

### 1. Interactive TUI Mode

```bash
cleankoda
# or targeting a specific workspace
cleankoda -ws /path/to/project
```

### 2. Local Headless Mode (Scripting & CI/CD)

```bash
# Positional prompt
cleankoda "Explain the architecture in src/cleankoda/agent.py"

# Explicit prompt flag
cleankoda -p "Generate unit tests for control_plane/policy.py"

# Piped stdin
cat src/cleankoda/tui.py | cleankoda "Review this file for potential bugs"
```

### 3. Remote Control Plane Server & Thin Remote Client

```bash
# Terminal 1: Start the Control Plane Gateway (REST + Resumable SSE + Warm Pool)
CLEANKODA_API_TOKEN=my-secret-token SANDBOX_BACKEND=auto uv run cleankoda --serve --host 127.0.0.1 --port 8000

# Terminal 2: Submit a prompt to the remote Control Plane and stream live SSE output
CLEANKODA_API_TOKEN=my-secret-token uv run cleankoda --remote http://127.0.0.1:8000 -p "Analyze the workspace"
```

See [docs/remote-execution.md](./docs/remote-execution.md) for the full REST & Resumable SSE API reference.

---

## Slash Commands

Slash commands work in both TUI mode and Headless mode:

- **`/issue`** `[show|clear|sync|<id_or_url>]`: View or select the active ticket/issue context via MCP.
- **`/plan`** `[goal]`: Generate a TDD implementation plan saved in isolated Control Plane storage and enter `REVIEWING_PLAN`.
- **`/execute`** `[all]`: Execute plan tasks step-by-step with automatic checkbox updates and HITL review checkpoints (`REVIEWING_CODE`) showing workspace diffs retrieved over RPC.
- **`/abort`**: Discard the active plan during `REVIEWING_PLAN` or pause execution during `REVIEWING_CODE`.
- **`/sandbox`** `[off|inspect|pool|image_name]`: Configure the sandbox image, inspect live isolation boundaries via `sys.inspect`, or display Warm Pool & TTL Reaper telemetry.
- **`/audit`** `[limit]`: Display recent Control Plane Policy Engine `ALLOW`/`DENY` audit records.
- **`/provider`** `[name]`: Switch LLM providers and manage API credentials securely.
- **`/model`** `[name]`: Select an LLM model for the active provider.
- **`/temp`** `[value]`: View or adjust LLM sampling temperature.
- **`/cost`**: Display conversation token usage (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `total_tokens`) and USD cost.
- **`/resume`** `[number|filename]`: Restore an archived conversation from Control Plane storage.
- **`/clear`**: Archive the current conversation, reset memory, and destroy any tainted ephemeral sandbox (never-recycle).
- **`/help`**: Display available commands.
- **`/exit`** (`aliases: /quit, /q`): Exit the application.

---

## Project Structure

```text
cleankoda/
├── docs/                                # Architecture, security & remote-execution guides
├── src/cleankoda/
│   ├── shared/                          # Shared boundary contract (RPC schemas, events, models, limits)
│   ├── control_plane/                   # Trusted Control Plane (policy, lifecycle, API, remote client)
│   │   ├── api/app.py                   # FastAPI Gateway (REST + Resumable SSE, Bearer auth)
│   │   ├── event_hub.py                 # Resumable TaskEventHub (Last-Event-ID replay)
│   │   ├── policy.py                    # Pre-execution PolicyEngine & immutable AuditLog
│   │   ├── remote_client.py             # Async HTTP + SSE client (--remote)
│   │   ├── sandbox_manager.py           # Warm Pool, Never-Recycle, TTL Reaper & Orphan Sweeper
│   │   ├── session.py                   # Isolated per-session SessionContext
│   │   ├── storage.py                   # Isolated ControlPlaneStorage (~/.local/share/cleankoda)
│   │   ├── task_runner.py               # Async remote task orchestrator (Claim -> Seed -> Run -> Harvest -> Destroy)
│   │   └── workspace_sync.py            # Secret-filtered seeding & controlled diff/artifact harvesting
│   ├── sandbox/                         # Boundary drivers & untrusted Data Plane runtime
│   │   ├── dockerfiles/sandbox.Dockerfile  # Hardened non-root base image with immutable rpc_agent.py
│   │   ├── drivers/                     # SandboxDriver ABC, Docker/gVisor/Kata, MicroVM, LocalProcess & factory
│   │   ├── rpc_agent.py                 # Zero-dependency in-sandbox JSON-RPC daemon (stdin/stdout)
│   │   ├── sandbox.py                   # Local CLI/TUI sandbox facade & policy-gated execute_rpc()
│   │   └── ...
│   ├── tools/                           # Thin Control Plane RPC proxy tools (zero direct host FS I/O)
│   ├── commands/                        # Slash command registry & handlers (/plan, /execute, /audit, /sandbox, ...)
│   ├── llm/                             # LiteLLM streaming service, provider catalog & 0o600 CredentialsStore
│   ├── its/                             # Issue Tracking System abstraction & Trello client
│   ├── memory/                          # Conversation memory, token/cost tracking & JSON persistence
│   ├── plans/                           # Atomic TDD Markdown PlanManager
│   ├── agent.py                         # ReAct Agent orchestrator (run_events() & run())
│   ├── config.py                        # AppConfig (~/.config/cleankoda/config.json)
│   ├── prompts.py                       # System, planning & execution prompts
│   ├── state.py                         # Observable per-session SessionState & allowed command guards
│   ├── tui.py                           # Interactive prompt-toolkit TUI
│   └── main.py                          # CLI entrypoint (--tui, --headless, --serve, --remote)
├── tests/                               # unit, security-boundary, lifecycle, and API/SSE tests
└── pyproject.toml                       # Dependencies & pyrefly configuration
```

---

## Development & Verification

```bash
# Run full test suite (209 unit, security-boundary, lifecycle, and API/SSE tests)
uv run pytest

# Run static type analysis
uv run pyrefly check src
```
