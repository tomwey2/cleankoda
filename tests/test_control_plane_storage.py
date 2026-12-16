"""Unit tests for isolated ControlPlaneStorage outside sandbox workspaces."""

from pathlib import Path

import pytest

from cleankoda.control_plane import ControlPlaneStorage, get_control_plane_state_root


def test_storage_paths_stay_strictly_outside_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "cp_state"
    workspace = tmp_path / "my_project"
    workspace.mkdir()
    monkeypatch.setenv("CLEANKODA_STATE_DIR", str(state_root))

    assert get_control_plane_state_root() == state_root.resolve()

    storage = ControlPlaneStorage.for_workspace(workspace)
    for path in (
        storage.project_dir,
        storage.memory_file,
        storage.conversations_dir,
        storage.plans_dir,
        storage.audit_log_file,
        storage.plan_file_for("add-auth", "42"),
    ):
        assert path.is_relative_to(state_root.resolve())
        assert not path.is_relative_to(workspace.resolve())


def test_storage_is_deterministic_and_unique_per_workspace(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    ws_a = tmp_path / "repo_a"
    ws_b = tmp_path / "repo_b"
    ws_a.mkdir()
    ws_b.mkdir()

    storage_a1 = ControlPlaneStorage.for_workspace(ws_a, state_root=state_root)
    storage_a2 = ControlPlaneStorage.for_workspace(ws_a, state_root=state_root)
    storage_b = ControlPlaneStorage.for_workspace(ws_b, state_root=state_root)

    assert storage_a1.project_dir == storage_a2.project_dir
    assert storage_a1.project_dir != storage_b.project_dir
