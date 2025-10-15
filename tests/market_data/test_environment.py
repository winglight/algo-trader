from __future__ import annotations

import os
from pathlib import Path

import pytest


def _prepare_env_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from src.market_data import environment as env_mod

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(env_mod, "_MODULE_ROOT", tmp_path)
    monkeypatch.setattr(env_mod, "_CONFIG_DIR", config_dir)
    monkeypatch.setattr(env_mod, "ROOT_ENV_PRIMARY_PATHS", env_mod._root_env_primary_paths())
    monkeypatch.setattr(env_mod, "ROOT_ENV_FALLBACK_PATHS", env_mod._root_env_fallback_paths())
    monkeypatch.setattr(env_mod, "MARKET_DATA_ENV_PRIMARY_PATHS", env_mod._market_env_primary_paths())
    monkeypatch.setattr(env_mod, "MARKET_DATA_ENV_FALLBACK_PATHS", env_mod._market_env_fallback_paths())
    monkeypatch.setattr(env_mod, "_ENV_LOADED", False)
    return env_mod


@pytest.fixture(autouse=True)
def _cleanup_env(monkeypatch: pytest.MonkeyPatch):
    preserved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(preserved)


def test_load_market_data_environment_prefers_service_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_mod = _prepare_env_module(tmp_path, monkeypatch)

    (tmp_path / ".env").write_text("IB_GATEWAY_PORT=1111\n", encoding="utf-8")
    service_env = tmp_path / "config" / "market_data_service.env"
    service_env.write_text("IB_GATEWAY_PORT=2222\n", encoding="utf-8")

    monkeypatch.delenv("IB_GATEWAY_PORT", raising=False)

    loaded = env_mod.load_market_data_environment()

    assert str(service_env) in loaded
    assert os.environ["IB_GATEWAY_PORT"] == "2222"


def test_load_market_data_environment_uses_fallback_example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_mod = _prepare_env_module(tmp_path, monkeypatch)

    example_env = tmp_path / "config" / "market_data_service.env.example"
    example_env.write_text("IB_GATEWAY_HOST=10.0.0.1\n", encoding="utf-8")

    monkeypatch.delenv("IB_GATEWAY_HOST", raising=False)

    loaded = env_mod.load_market_data_environment()

    assert str(example_env) in loaded
    assert os.environ["IB_GATEWAY_HOST"] == "10.0.0.1"
