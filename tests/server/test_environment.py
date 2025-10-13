"""Tests for server environment loading utilities."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import server.environment as env_module


def test_parse_env_file_supports_export_prefix(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("""
export REDIS_URL=redis://localhost:6379/0
export APP_DEBUG=true
""".strip()
    )

    values = env_module.parse_env_file(env_path)

    assert values == {
        "REDIS_URL": "redis://localhost:6379/0",
        "APP_DEBUG": "true",
    }


def test_load_server_environment_reads_export_lines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("export ADMIN_USERNAME=demo\n")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ADMIN_USERNAME", "old-value")

    loaded = env_module.load_server_environment(
        root_primary_paths=(env_path,),
        root_fallback_paths=(),
        server_primary_paths=(),
        server_fallback_paths=(),
    )

    assert os.environ["ADMIN_USERNAME"] == "demo"
    assert loaded[str(env_path)] == {"ADMIN_USERNAME": "demo"}


def test_ensure_server_env_loaded_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("ADMIN_PASSWORD=secret\n")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    monkeypatch.setattr(env_module, "_ENV_LOADED", False, raising=False)
    monkeypatch.setattr(env_module, "ROOT_ENV_PRIMARY_PATHS", (env_path,))
    monkeypatch.setattr(env_module, "ROOT_ENV_FALLBACK_PATHS", ())
    monkeypatch.setattr(env_module, "SERVER_ENV_PRIMARY_PATHS", ())
    monkeypatch.setattr(env_module, "SERVER_ENV_FALLBACK_PATHS", ())

    env_module.ensure_server_env_loaded()
    assert os.environ["ADMIN_PASSWORD"] == "secret"

    os.environ["ADMIN_PASSWORD"] = "override"
    env_module.ensure_server_env_loaded()
    assert os.environ["ADMIN_PASSWORD"] == "override"
