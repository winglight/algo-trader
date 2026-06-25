from __future__ import annotations

from pathlib import Path

from scripts.env.generate_agents_service_env import generate_agents_service_env
from scripts.env.generate_strategy_studio_service_env import (
    generate_strategy_studio_service_env,
)
import src.agents_service.config as agents_config
from src.agents_service.config import load_agents_service_settings


def test_generate_agents_service_env_uses_local_strategy_studio_url_by_default(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("DOCKER_CONTAINER", raising=False)

    output = tmp_path / "agents_service.env"
    generate_agents_service_env(output, overwrite=True)
    content = output.read_text(encoding="utf-8")

    assert 'AGENTS_STRATEGY_STUDIO_URL="http://127.0.0.1:8112"' in content


def test_generate_agents_service_env_uses_docker_registry_hostname(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DOCKER_CONTAINER", "1")

    output = tmp_path / "agents_service.env"
    generate_agents_service_env(output, overwrite=True)
    content = output.read_text(encoding="utf-8")

    assert 'AGENTS_STRATEGY_STUDIO_URL="http://strategy-studio-service:8112"' in content
    assert "AGENTS_GUEST_ACCESS_ENABLED=true" in content
    assert 'AGENTS_SERVICE_REGISTRY_HOST="agents-service"' in content
    assert "REDIS_URL=redis://" in content or 'REDIS_URL="redis://' in content
    assert '@redis:6379/0' in content


def test_generate_strategy_studio_service_env_uses_docker_registry_hostname(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DOCKER_CONTAINER", "1")

    output = tmp_path / "strategy_studio_service.env"
    generate_strategy_studio_service_env(output, overwrite=True)
    content = output.read_text(encoding="utf-8")

    assert 'STRATEGY_STUDIO_SERVICE_REGISTRY_HOST="strategy-studio-service"' in content
    assert "REDIS_URL=redis://" in content or 'REDIS_URL="redis://' in content
    assert '@redis:6379/0' in content


def test_agents_service_settings_normalizes_container_studio_url_for_local_runtime(
    monkeypatch,
) -> None:
    monkeypatch.delenv("DOCKER_CONTAINER", raising=False)
    monkeypatch.setattr(agents_config, "_running_in_container", lambda env: False)

    settings = load_agents_service_settings(
        env={
            "AGENTS_STRATEGY_STUDIO_URL": "http://strategy-studio-service:8112",
        }
    )

    assert settings.strategy_studio_url == "http://127.0.0.1:8112"


def test_agents_service_settings_normalizes_local_studio_url_for_container(
    monkeypatch,
) -> None:
    monkeypatch.setattr(agents_config, "_running_in_container", lambda env: True)

    settings = load_agents_service_settings(
        env={
            "AGENTS_STRATEGY_STUDIO_URL": "http://127.0.0.1:8112",
        }
    )

    assert settings.strategy_studio_url == "http://cloud-strategy-studio-service:8112"
