"""Tests for secret-filtered workspace seeding, artifact harvesting, and safe host apply."""

import asyncio
from pathlib import Path

import pytest

from cleankoda.control_plane import (
    SandboxLifecycleManager,
    SandboxManagerConfig,
    apply_harvested_changes,
    harvest_workspace_changes,
    seed_workspace,
)
from cleankoda.sandbox import LocalProcessSandboxDriver
from cleankoda.shared import HarvestResult, HarvestedFile, RpcMethod, SandboxSpec


def test_seed_filters_secrets_and_end_to_end_harvest_apply(tmp_path: Path) -> None:
    host_repo = tmp_path / "repo"
    (host_repo / "src").mkdir(parents=True)
    (host_repo / ".git").mkdir()
    (host_repo / "node_modules" / "pkg").mkdir(parents=True)

    # Allowed project files
    (host_repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (host_repo / ".env.example").write_text("API_KEY=changeme\n", encoding="utf-8")

    # Secret files that MUST NOT enter the sandbox
    (host_repo / ".env").write_text("OPENAI_API_KEY=sk-real-secret\n", encoding="utf-8")
    (host_repo / ".env.local").write_text("DB_PASS=topsecret\n", encoding="utf-8")
    (host_repo / "private.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (host_repo / ".git" / "config").write_text("[remote \"origin\"]\nurl = https://token@git\n", encoding="utf-8")

    # Ignored directory file
    (host_repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

    async def _run() -> None:
        driver = LocalProcessSandboxDriver()
        cfg = SandboxManagerConfig(
            warm_pool_size=0,
            default_spec=SandboxSpec(image_id="host", ephemeral_workspace=True),
        )
        manager = SandboxLifecycleManager(driver=driver, config=cfg)

        try:
            await manager.start()
            sbx = await manager.claim_sandbox(owner="sync-test")

            seed_report = await seed_workspace(manager, sbx.sandbox_id, host_repo)
            assert sorted(seed_report.seeded_files) == [".env.example", "src/app.py"]
            assert ".env" in seed_report.skipped_secrets
            assert ".env.local" in seed_report.skipped_secrets
            assert "private.key" in seed_report.skipped_secrets
            assert ".git/config" in seed_report.skipped_secrets
            assert "node_modules/pkg/index.js" in seed_report.skipped_ignored

            # Verify sandbox truly contains ZERO secret files
            glob_resp = await manager.execute_rpc(
                sbx.sandbox_id,
                RpcMethod.FS_GLOB,
                {"pattern": "**/*", "hidden": True},
            )
            assert glob_resp.ok is True
            sandbox_matches = glob_resp.data["matches"]
            assert ".env" not in sandbox_matches
            assert "private.key" not in sandbox_matches
            assert ".git/config" not in sandbox_matches

            # Agent edits src/app.py and creates src/helper.py inside ephemeral sandbox
            mod_resp = await manager.execute_rpc(
                sbx.sandbox_id,
                RpcMethod.FS_WRITE,
                {"path": "src/app.py", "content": "VALUE = 2\n"},
            )
            assert mod_resp.ok is True

            add_resp = await manager.execute_rpc(
                sbx.sandbox_id,
                RpcMethod.FS_WRITE,
                {"path": "src/helper.py", "content": "def helper() -> int:\n    return 2\n"},
            )
            assert add_resp.ok is True

            # Host workspace MUST still be untouched prior to explicit apply!
            assert (host_repo / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
            assert not (host_repo / "src" / "helper.py").exists()

            # Harvest validated changes out of the ephemeral sandbox
            harvest = await harvest_workspace_changes(
                manager,
                sbx.sandbox_id,
                initial_hashes=seed_report.initial_hashes,
                original_contents={"src/app.py": "VALUE = 1\n"},
            )
            assert harvest.added == ["src/helper.py"]
            assert harvest.modified == ["src/app.py"]
            assert harvest.deleted == []
            assert "-VALUE = 1" in harvest.unified_diff
            assert "+VALUE = 2" in harvest.unified_diff

            # Explicit opt-in apply after review
            applied = apply_harvested_changes(host_repo, harvest)
            assert sorted(applied) == ["src/app.py", "src/helper.py"]
            assert (host_repo / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
            assert (host_repo / "src" / "helper.py").read_text(encoding="utf-8") == (
                "def helper() -> int:\n    return 2\n"
            )
        finally:
            await manager.shutdown()

    asyncio.run(_run())


def test_apply_harvested_changes_blocks_unsafe_paths(tmp_path: Path) -> None:
    host_repo = tmp_path / "repo"
    host_repo.mkdir()

    for bad_path in ("../outside.txt", "/etc/pwned", ".env", ".git/hooks/pre-commit"):
        bad_harvest = HarvestResult(
            added=[bad_path],
            files={
                bad_path: HarvestedFile(
                    path=bad_path,
                    content="malicious",
                    bytes=9,
                    sha256="deadbeef",
                )
            },
        )
        with pytest.raises(PermissionError):
            apply_harvested_changes(host_repo, bad_harvest)
