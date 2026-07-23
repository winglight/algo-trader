from __future__ import annotations

from pathlib import Path

from scripts.env.generate_strategy_env import generate_strategy_env


def test_generate_strategy_env_uses_docker_risk_service_hostname(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DOCKER_CONTAINER", "1")

    output = tmp_path / "strategy_service.env"
    generate_strategy_env(output, overwrite=True)
    content = output.read_text(encoding="utf-8")

    assert 'STRATEGY_RISK_BASE_URL="http://risk-service:8103"' in content
    assert "STRATEGY_AUTO_SEED_PUBLIC_TEMPLATES=true" in content
