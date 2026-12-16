"""Secret-filtered workspace seeding and controlled artifact harvesting over RPC."""

from dataclasses import dataclass, field
import difflib
import hashlib
from pathlib import Path, PurePosixPath

from cleankoda.control_plane.policy import ALLOWED_ENV_TEMPLATES
from cleankoda.control_plane.sandbox_manager import SandboxLifecycleManager
from cleankoda.shared.limits import (
    DEFAULT_MAX_SEED_FILES,
    DEFAULT_MAX_SEED_TOTAL_BYTES,
    MAX_FILE_BYTES,
)
from cleankoda.shared.models import HarvestedFile, HarvestResult, SeedReport
from cleankoda.shared.protocol import RpcMethod

DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "target",
    "build",
    "dist",
    ".agents",
    ".cleankoda",
})

DEFAULT_SECRET_EXTENSIONS: frozenset[str] = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
})

DEFAULT_SECRET_FILENAMES: frozenset[str] = frozenset({
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class WorkspaceSyncFilter:
    """Rules determining which files may cross into or out of an ephemeral sandbox."""

    ignored_dirs: frozenset[str] = field(default=DEFAULT_IGNORED_DIRS)
    secret_extensions: frozenset[str] = field(default=DEFAULT_SECRET_EXTENSIONS)
    secret_filenames: frozenset[str] = field(default=DEFAULT_SECRET_FILENAMES)
    max_files: int = DEFAULT_MAX_SEED_FILES
    max_total_bytes: int = DEFAULT_MAX_SEED_TOTAL_BYTES
    max_file_bytes: int = MAX_FILE_BYTES

    def is_secret_path(self, rel_path: PurePosixPath) -> bool:
        """Return True if a relative path refers to a secret file that must never enter a sandbox."""
        parts = rel_path.parts
        lowered_parts = [p.lower() for p in parts]

        for part in lowered_parts:
            if (part == ".env" or part.startswith(".env.")) and (
                part not in ALLOWED_ENV_TEMPLATES
            ):
                return True
            if part in self.secret_filenames:
                return True

        if lowered_parts:
            filename = lowered_parts[-1]
            for ext in self.secret_extensions:
                if filename.endswith(ext):
                    return True

        # Protect .git/config (may contain embedded tokens) and .git/hooks
        for idx, part in enumerate(lowered_parts):
            if part == ".git" and idx + 1 < len(lowered_parts):
                if lowered_parts[idx + 1] in ("config", "hooks"):
                    return True

        return False

    def is_ignored_path(self, rel_path: PurePosixPath) -> bool:
        """Return True if any path component belongs to an ignored build/VCS/cache directory."""
        return any(part in self.ignored_dirs for part in rel_path.parts[:-1]) or (
            len(rel_path.parts) == 1 and rel_path.parts[0] in self.ignored_dirs
        )


async def seed_workspace(
    manager: SandboxLifecycleManager,
    sandbox_id: str,
    host_workspace: Path,
    sync_filter: WorkspaceSyncFilter | None = None,
) -> SeedReport:
    """Copy non-secret UTF-8 project files from `host_workspace` into an ephemeral sandbox via RPC."""
    flt = sync_filter or WorkspaceSyncFilter()
    root = host_workspace.resolve()
    report = SeedReport()

    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue

        rel = path.relative_to(root)
        rel_posix = PurePosixPath(rel.as_posix())
        rel_str = rel_posix.as_posix()

        # Check secrets BEFORE ignored directories so .git/config is explicitly flagged as secret.
        if flt.is_secret_path(rel_posix):
            report.skipped_secrets.append(rel_str)
            continue

        if flt.is_ignored_path(rel_posix):
            report.skipped_ignored.append(rel_str)
            continue

        # Block symlinks resolving outside the host workspace root.
        try:
            resolved_file = path.resolve()
        except OSError:
            report.skipped_ignored.append(rel_str)
            continue
        if not resolved_file.is_relative_to(root):
            report.skipped_secrets.append(rel_str)
            continue

        if len(report.seeded_files) >= flt.max_files:
            report.skipped_ignored.append(rel_str)
            continue

        try:
            raw = resolved_file.read_bytes()
        except OSError:
            report.skipped_ignored.append(rel_str)
            continue

        if len(raw) > flt.max_file_bytes or report.total_bytes + len(raw) > flt.max_total_bytes:
            report.skipped_ignored.append(rel_str)
            continue

        # Skip binary files safely.
        if b"\x00" in raw:
            report.skipped_ignored.append(rel_str)
            continue

        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            report.skipped_ignored.append(rel_str)
            continue

        resp = await manager.execute_rpc(
            sandbox_id,
            RpcMethod.FS_WRITE,
            {"path": rel_str, "content": content},
        )
        if not resp.ok:
            report.skipped_ignored.append(rel_str)
            continue

        encoded = content.encode("utf-8")
        report.seeded_files.append(rel_str)
        report.total_bytes += len(encoded)
        report.initial_hashes[rel_str] = _sha256_bytes(encoded)

    return report


async def harvest_workspace_changes(
    manager: SandboxLifecycleManager,
    sandbox_id: str,
    initial_hashes: dict[str, str],
    original_contents: dict[str, str] | None = None,
    sync_filter: WorkspaceSyncFilter | None = None,
) -> HarvestResult:
    """Harvest added, modified, and deleted workspace files from an ephemeral sandbox via RPC."""
    flt = sync_filter or WorkspaceSyncFilter()
    result = HarvestResult()

    glob_resp = await manager.execute_rpc(
        sandbox_id,
        RpcMethod.FS_GLOB,
        {"pattern": "**/*", "path": ".", "hidden": True, "limit": 1000},
    )
    if not glob_resp.ok:
        return result

    sandbox_paths = [str(p) for p in glob_resp.data.get("matches", [])]
    seen_files: set[str] = set()
    diff_chunks: list[str] = []

    for rel_str in sorted(sandbox_paths):
        rel_posix = PurePosixPath(rel_str.replace("\\", "/"))
        if rel_posix.is_absolute() or ".." in rel_posix.parts:
            result.skipped_paths.append(rel_str)
            continue
        if flt.is_secret_path(rel_posix):
            result.skipped_paths.append(rel_str)
            continue
        if flt.is_ignored_path(rel_posix):
            continue

        read_resp = await manager.execute_rpc(
            sandbox_id,
            RpcMethod.FS_READ,
            {"path": rel_str},
        )
        if not read_resp.ok:
            err = (read_resp.error or "").lower()
            if "is a directory" not in err:
                result.skipped_paths.append(rel_str)
            continue

        content = str(read_resp.data.get("content", ""))
        encoded = content.encode("utf-8")
        digest = _sha256_bytes(encoded)
        seen_files.add(rel_str)

        old_hash = initial_hashes.get(rel_str)
        if old_hash is None:
            result.added.append(rel_str)
            result.files[rel_str] = HarvestedFile(
                path=rel_str,
                content=content,
                bytes=len(encoded),
                sha256=digest,
                truncated=read_resp.truncated,
            )
            diff_lines = list(
                difflib.unified_diff(
                    [],
                    content.splitlines(keepends=True),
                    fromfile="/dev/null",
                    tofile=f"b/{rel_str}",
                )
            )
            diff_chunks.append("".join(diff_lines))
        elif digest != old_hash:
            result.modified.append(rel_str)
            result.files[rel_str] = HarvestedFile(
                path=rel_str,
                content=content,
                bytes=len(encoded),
                sha256=digest,
                truncated=read_resp.truncated,
            )
            before_text = (original_contents or {}).get(rel_str, "")
            diff_lines = list(
                difflib.unified_diff(
                    before_text.splitlines(keepends=True),
                    content.splitlines(keepends=True),
                    fromfile=f"a/{rel_str}",
                    tofile=f"b/{rel_str}",
                )
            )
            diff_chunks.append("".join(diff_lines))

    for orig_path in sorted(initial_hashes.keys()):
        if orig_path not in seen_files:
            result.deleted.append(orig_path)

    result.unified_diff = "\n".join(chunk.rstrip("\n") for chunk in diff_chunks if chunk).strip()
    return result


def apply_harvested_changes(
    host_workspace: Path,
    harvest: HarvestResult,
    *,
    delete_removed: bool = False,
    sync_filter: WorkspaceSyncFilter | None = None,
) -> list[str]:
    """Explicitly apply validated harvested changes back to `host_workspace` after review."""
    flt = sync_filter or WorkspaceSyncFilter()
    root = host_workspace.resolve()
    applied: list[str] = []

    def _safe_host_target(rel_str: str) -> Path:
        normalized = rel_str.replace("\\", "/")
        rel_posix = PurePosixPath(normalized)
        if not normalized or "\x00" in normalized or rel_posix.is_absolute() or ".." in rel_posix.parts:
            raise PermissionError(f"Refusing to apply unsafe harvested path: '{rel_str}'.")
        if flt.is_secret_path(rel_posix) or ".git" in [p.lower() for p in rel_posix.parts]:
            raise PermissionError(f"Refusing to write protected or secret path: '{rel_str}'.")

        raw_target = root / Path(normalized)
        if raw_target.is_symlink():
            raise PermissionError(f"Refusing to write through symlink: '{rel_str}'.")
        resolved = raw_target.resolve()
        if not resolved.is_relative_to(root):
            raise PermissionError(f"Refusing to write outside host workspace: '{rel_str}'.")
        return resolved

    # Validate all paths up front before modifying anything on disk.
    validated_writes: list[tuple[str, Path, str]] = []
    for rel_str, harvested_file in sorted(harvest.files.items()):
        target = _safe_host_target(rel_str)
        validated_writes.append((rel_str, target, harvested_file.content))

    validated_deletes: list[tuple[str, Path]] = []
    if delete_removed:
        for rel_str in sorted(harvest.deleted):
            target = _safe_host_target(rel_str)
            validated_deletes.append((rel_str, target))

    for rel_str, target, content in validated_writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        applied.append(rel_str)

    for rel_str, target in validated_deletes:
        if target.is_file():
            target.unlink()
            applied.append(rel_str)

    return applied
