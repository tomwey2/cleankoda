import pytest


@pytest.fixture(autouse=True)
def isolate_config(tmp_path, monkeypatch):
    # Automatically redirects all config and Control Plane state files to temporary Pytest directory
    monkeypatch.setenv("CLEANKODA_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CLEANKODA_STATE_DIR", str(tmp_path / "state"))
