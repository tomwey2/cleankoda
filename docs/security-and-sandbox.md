# Security Model, Policy Engine & Sandbox Drivers

`cleankoda` applies **defense-in-depth** across four layers so that even a prompt-injected or hallucinating coding agent cannot steal Control Plane secrets, escape the workspace, exhaust host resources, or pivot across internal networks.

---

## 1. Isolation Spectrum & Pluggable Drivers

All execution runtimes implement the `SandboxDriver` interface (`src/cleankoda/sandbox/drivers/base.py`):

| Backend (`SANDBOX_BACKEND`) | Driver Class | `IsolationLevel` | Boundary Strength & Use Case |
| :--- | :--- | :--- | :--- |
| `microvm` *(pluggable)* | `MicroVMSandboxDriver` | `microvm` | Hardware-virtualized dedicated kernel via `MicroVMTransport` (Firecracker `vsock`, E2B, Modal, Fly). Gold standard for hostile multi-tenant workloads. |
| `gvisor` / `kata` | `DockerSandboxDriver(runtime=...)` | `gvisor_kata` | User-space syscall kernel (`runsc`) or lightweight VM runtime (`kata-runtime`) running OCI images. Strong production isolation. |
| `docker` | `DockerSandboxDriver` | `hardened_docker` | Hardened ephemeral container per session (air-gapped, read-only rootfs, all caps dropped, cgroup limits). Suitable for single-tenant / internal CI. |
| `local_process` | `LocalProcessSandboxDriver` | `process_dev_only` | Scrubbed subprocess + ephemeral temp directory + POSIX `setrlimit` + `os.killpg`. **Development & testing only — never for hostile untrusted code.** |

### Fail-Closed Semantics
- **Explicit Backend Selection (`select_sandbox_driver`):** Requesting `docker`, `gvisor`, or `kata` fails immediately with `RuntimeError` if the Docker daemon is unreachable. Only `auto` or explicit `local_process` uses `LocalProcessSandboxDriver`, and `/health` + the TUI status bar prominently surface `PROCESS_DEV_ONLY`.
- **Local CLI Fail-Closed (`Sandbox`):** When `/sandbox <image>` fails to start a container, `cleankoda` transitions into `UnavailableEnvironment` (`✖ UNAVAILABLE (fail-closed)`) and refuses command/tool execution rather than silently falling back to the host. Users must explicitly run `/sandbox off` to opt into local dev-only execution.

---

## 2. Hardened Container Configuration

`DockerSandboxDriver` provisions every sandbox with strict kernel and filesystem caps:

| Protection | Enforcement |
| :--- | :--- |
| **Network Air-Gap** | `network_mode="none"` (`NetworkPolicy.NONE`) — zero outbound internet, blocks cloud metadata SSRF (`169.254.169.254`) and internal RFC1918 networks. `NetworkPolicy.ALLOWLIST_PROXY` is reserved in the contract and fails closed until an L7 proxy is configured. |
| **Immutable RootFS** | `read_only=True` with bounded `tmpfs` mounts for `/tmp` (`noexec,nosuid`) and ephemeral `/workspace` (`nosuid`). |
| **Privilege & Capability Drop** | Non-root `user="1000:1000"`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`. |
| **Resource & Fork-Bomb Caps** | `pids_limit=64` (configurable), `mem_limit` + matching `memswap_limit` (prevents swap bypass), `nano_cpus`. |
| **Zero Secrets & Zero Host Caches** | Clean container environment (`HOME=/tmp`, `CI=true`, `TERM=dumb`). No LLM API keys, no Control Plane env vars, and no read-write host cache mounts (`~/.m2`, `~/.cache/pip`). |
| **Orphan Sweeping** | Every container is labeled `cleankoda.managed=true` and `cleankoda.sandbox_id=<id>`. `SandboxLifecycleManager.start()` sweeps orphaned containers left behind by prior crashes. |
| **Never-Recycle Ephemerality** | Once a sandbox is claimed from the Warm Pool (`ASSIGNED`), it is treated as tainted and permanently destroyed (`docker rm -f`) on task completion, `/clear`, or TTL expiry. |

### Building the Hardened Base Image

The parameterizable Dockerfile at `src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile` bakes in the non-root user (`1000:1000`) and immutable `/opt/sandbox/rpc_agent.py` (`chmod 555`):

```bash
# Default Python 3.12 + uv image
docker build -f src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile \
  -t cleankoda-sandbox:local src/cleankoda/sandbox/

# Custom base image (e.g., Python 3.11)
docker build --build-arg BASE_IMAGE=ghcr.io/astral-sh/uv:python3.11-bookworm-slim \
  -f src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile \
  -t cleankoda-sandbox:py311 src/cleankoda/sandbox/
```

---

## 3. Typed JSON-RPC Boundary & `rpc_agent.py`

All five agent tools (`ReadFile`, `WriteFile`, `ListDir`, `Glob`, `Bash`) operate **exclusively** across the typed JSON-RPC boundary — none of them access the host filesystem directly.

Inside the sandbox, `src/cleankoda/sandbox/rpc_agent.py` runs as a zero-dependency stdlib Python process over single-shot `stdin`/`stdout` (transported via `docker exec -i` or MicroVM `vsock` — requiring **zero open network ports** inside the sandbox):

| RPC Method | Purpose | In-Sandbox Guardrails |
| :--- | :--- | :--- |
| `fs.read` | Read a UTF-8 file from `/workspace` | Rejects absolute paths & `..`; resolves symlinks via `Path.resolve().is_relative_to(WORKSPACE)`; caps reads at `MAX_FILE_BYTES` (500 KiB). |
| `fs.write` | Write a UTF-8 file inside `/workspace` | Blocks dangling/escaping symlinks and payloads exceeding `MAX_FILE_BYTES`. |
| `fs.list` | Shallow directory listing | Confined to `WORKSPACE`. |
| `fs.glob` | Recursive pattern search | Blocks `..` and absolute patterns; verifies every resolved match stays inside `WORKSPACE`. |
| `exec.shell` | Run a shell command in `/workspace` | Runs in a dedicated POSIX session (`start_new_session=True`), kills entire process group with `os.killpg(pid, SIGKILL)` on timeout (`exit_code=124`), strips any sensitive env keys, and bounds stdout/stderr in memory at `MAX_OUTPUT_BYTES` (64 KiB) to prevent OOM log-flooding. |
| `sys.inspect` | Isolation verification probe | Reports `uid`, `gid`, `hostname`, `workspace`, `rootfs_readonly` write-probe result, `env_keys` (never values), and `leaked_sensitive_keys`. |

Verify live isolation from the CLI at any time with:

```text
/sandbox inspect
```

---

## 4. Control Plane `PolicyEngine` & `AuditLog`

Every RPC request is evaluated by `PolicyEngine.evaluate()` (`src/cleankoda/control_plane/policy.py`) **before** it crosses into the Data Plane:

- **Path Confinement:** Rejects absolute paths, `~`, null bytes, and `..` traversal segments.
- **Secret File Protection:** Blocks access to `.env`, `.env.local`, `.env.production`, `.env.secret`, etc., while permitting template files (`.env.example`, `.env.template`, `.env.dist`, `.env.sample`).
- **Git Hook & Config Protection:** Blocks writes to `.git/hooks/*` and `.git/config`.
- **Payload, Timeout & Quota Enforcement:** Enforces `max_file_bytes`, `[min_timeout_s, max_timeout_s]`, shell system-directory guardrails (`/etc`, `/proc`, `/sys`, `/root`, `/var`, `/dev`), and `max_rpc_calls_per_session` (default `500`).
- **Immutable Audit Trail:** Every `ALLOW` and `DENY` decision is recorded in an in-memory ring buffer and persisted append-only to `audit.jsonl` inside `ControlPlaneStorage`. Inspect live via `/audit [limit]` or `GET /api/v1/audit`.

---

## 5. Secret-Filtered Workspace Sync & Controlled Harvesting

When operating with ephemeral sandboxes (`ephemeral_workspace=True`, standard for Remote Execution), `src/cleankoda/control_plane/workspace_sync.py` cleanly separates host repositories from untrusted execution:

1. **`seed_workspace()`:** Copies UTF-8 project files into `/workspace` via `fs.write` RPC while strictly excluding secrets (`.env*` except templates, `*.pem`, `*.key`, `id_rsa*`, `.netrc`, `.npmrc`, `.pypirc`, `credentials.json`, `.git/config`, `.git/hooks/*`), binaries, escaping symlinks, and build/VCS folders (`.git`, `.venv`, `node_modules`, `__pycache__`, `target`, `build`, `dist`, `.agents`, `.cleankoda`). Records initial SHA-256 hashes.
2. **`harvest_workspace_changes()`:** Lists and reads files back through `PolicyEngine` + `fs.read`, computing `added`, `modified`, `deleted`, size-capped `HarvestedFile` payloads, and a `unified_diff` — leaving the host workspace completely untouched.
3. **`apply_harvested_changes()`:** Explicit opt-in host write-back (after human/HITL review) that re-validates every target path against traversal, symlinks, `.env*`, and `.git/*` before writing anything to disk.

---

## 6. Architectural Design Decisions

### ADR-1: Polyglot Sandbox Images & In-Sandbox `rpc_agent` Packaging

#### Problem Statement
Unlike raw `bash -c` execution, the Control Plane + MicroVM Sandbox pattern drives every sandbox through an in-sandbox JSON-RPC daemon (`rpc_agent`) over `stdin`/`stdout` (enforcing path/symlink confinement, `os.killpg` process-group kills, and bounded output reads without opening any network port).

However, `cleankoda` supports multiple language stacks in `AVAILABLE_IMAGES` (`src/cleankoda/sandbox/config.py`) — including Python (`uv`), Java (`maven`, `gradle`), Node.js, and Ubuntu. Off-the-shelf Java or Node.js images do not include `python3`, a non-root `sandbox` user (`1000:1000`), or `/opt/sandbox/rpc_agent.py`.

#### Options Evaluated

| Criterion | Option A: Wrapper Dockerfiles + Python `rpc_agent.py` *(Chosen)* | Option B: Static Linux Binary (Go / Rust) as `rpc_agent` |
| :--- | :--- | :--- |
| **Mechanism** | Thin, parameterizable wrapper images (`ARG BASE_IMAGE`) install `python3` if absent, provision non-root UID/GID `1000`, and bake `/opt/sandbox/rpc_agent.py` (`chmod 555`) into the image. | Single dependency-free binary (~2–5 MB) requiring no `python3` in the target image; can be read-only bind-mounted locally or copied into remote VM images. |
| **Strengths** | 100% Python (matches the existing stack), easy to test and maintain, zero secondary toolchain/cross-compilation overhead. | Works in any minimal Linux image (Java, Node, Rust, Alpine) with minimal memory and startup latency (< 5 ms). |
| **Trade-Offs** | Curated runtime images must be pre-built per stack instead of running arbitrary raw Docker Hub images unmodified. | Introduces a second language and multi-arch (`amd64`/`arm64`) build pipeline. |
| **Remote-Execution Fit** | **High** — remote MicroVM fleets (Firecracker, E2B, Modal) use curated pre-built rootfs images/snapshots anyway because host bind mounts do not exist remotely. | **High** — leaner VM templates, at higher initial build complexity. |

#### Decision & Evolution Path
`cleankoda` adopts **Option A** via `src/cleankoda/sandbox/dockerfiles/sandbox.Dockerfile` and zero-dependency `src/cleankoda/sandbox/rpc_agent.py`. Because the boundary contract is **strictly newline-delimited JSON-RPC over `stdin`/`stdout`**, `rpc_agent.py` can later be replaced 1:1 with a static Go/Rust binary without changing a single line in the Control Plane, Policy Engine, or API Gateway.

---

### ADR-2: Network Egress & Package Downloads Under `--network=none`

#### Problem Statement
The strongest defense against **data exfiltration** (prompt-injected code uploading repository contents to an external server) and **SSRF / lateral movement** (probing cloud metadata at `169.254.169.254` or internal services in a remote cluster) is **`--network=none`** (complete air-gap: no network interface inside the sandbox).

The trade-off is that real coding workflows often invoke package managers (`uv sync`, `pip install`, `mvn test`, `npm install`), which fail when a required dependency is not yet present locally. Previously, `cleankoda` worked around this with `network_mode="bridge"` (full internet + host-bridge access) and read-write host cache mounts (`~/.m2`, `~/.cache/pip`), which broke air-gap isolation and risked host cache poisoning.

#### Options Evaluated

1. **Option 1 — Strict Air-Gap (`--network=none`) + Pre-Baked Images:**
   - Zero network stack; all dependencies live inside pre-built runtime images or snapshots.
   - *Trade-off:* Maximum security and zero extra infrastructure, but inflexible when an agent needs to add a new library on the fly.
2. **Option 2 — Dedicated L7 Allowlist Egress Proxy:**
   - Sandbox still has no direct internet route, communicating only through a controlled HTTP/HTTPS proxy on an isolated internal network.
   - Proxy enforces an explicit domain allowlist (e.g., `pypi.org`, `files.pythonhosted.org`, `repo.maven.apache.org`, `registry.npmjs.org`), hard-blocks all private/link-local CIDRs (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.1`, `169.254.169.254`), and injects private-registry credentials on the Control Plane side.
   - *Trade-off:* Supports dynamic builds safely in remote deployments, at the cost of operating a dedicated proxy sidecar/service.
3. **Option 3 — Two-Stage `NetworkPolicy` Contract *(Chosen)*:**
   - Enforce **`NetworkPolicy.NONE` (`--network=none`) as the secure default**, removing open `bridge` networking and `rw` host cache mounts immediately.
   - Model **`NetworkPolicy.ALLOWLIST_PROXY`** directly in `shared/models.py` (failing closed until a proxy is explicitly configured) so an L7 allowlist proxy can be attached later for dynamic remote builds without breaking the driver or API contract.

#### Decision
`cleankoda` implements **Option 3**: air-gapped execution (`NetworkPolicy.NONE`) is enforced everywhere by default, while `NetworkPolicy.ALLOWLIST_PROXY` reserves the clean extension point for controlled registry egress in production remote fleets.
