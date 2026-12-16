"""Trust-boundary constants and default resource caps for sandboxed execution."""

DEFAULT_MEMORY_LIMIT: str = "512m"
DEFAULT_CPU_LIMIT: float = 1.0
DEFAULT_PIDS_LIMIT: int = 64
DEFAULT_WORKSPACE_TMPFS_MB: int = 256
DEFAULT_TMP_TMPFS_MB: int = 64

DEFAULT_RPC_TIMEOUT_S: float = 30.0
MIN_RPC_TIMEOUT_S: float = 0.5
MAX_RPC_TIMEOUT_S: float = 120.0
RPC_OUTER_TIMEOUT_GRACE_S: float = 2.0

DEFAULT_WARM_POOL_SIZE: int = 0
DEFAULT_REMOTE_WARM_POOL_SIZE: int = 2
DEFAULT_IDLE_TTL_S: float = 600.0
DEFAULT_MAX_TTL_S: float = 3600.0
DEFAULT_REAPER_INTERVAL_S: float = 15.0

DEFAULT_MAX_SEED_FILES: int = 500
DEFAULT_MAX_SEED_TOTAL_BYTES: int = 10_000_000

MAX_OUTPUT_BYTES: int = 65_536
MAX_FILE_BYTES: int = 512_000
MAX_RPC_FRAME_BYTES: int = 2 * MAX_OUTPUT_BYTES + MAX_FILE_BYTES + 65_536

SANDBOX_UID: int = 1000
SANDBOX_GID: int = 1000
SANDBOX_WORKSPACE_DIR: str = "/workspace"
SANDBOX_AGENT_PATH: str = "/opt/sandbox/rpc_agent.py"

MANAGED_LABEL_KEY: str = "cleankoda.managed"
MANAGED_LABEL_VALUE: str = "true"
SANDBOX_ID_LABEL_KEY: str = "cleankoda.sandbox_id"

SAFE_LOCAL_ENV_ALLOWLIST: frozenset[str] = frozenset({
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
})
