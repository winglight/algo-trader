from __future__ import annotations

from pathlib import Path

from scripts import _env_shared
from scripts.generate_strategy_env import generate_strategy_env


def test_strategy_env_uses_root_orders_settings(
    tmp_path: Path, monkeypatch
) -> None:
    """Generated strategy env files should adopt Orders service defaults."""

    monkeypatch.setattr(_env_shared, "ROOT_DIR", tmp_path)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            (
                "ORDERS_SERVICE_URL=http://orders.example.com:9000",
                "ORDERS_SERVICE_TIMEOUT=15.5",
                "ORDERS_REDIS_CHANNEL_PREFIX=strategy.",
                "ORDERS_REDIS_STATUS_CHANNEL=orders.status.dev",
                "ORDERS_REDIS_FILL_CHANNEL=orders.fill.dev",
            )
        )
        + "\n",
        encoding="utf-8",
    )

    output_path = tmp_path / "config/strategy_service.env"
    generated = generate_strategy_env(output_path, overwrite=True)

    content = generated.read_text(encoding="utf-8")

    assert "STRATEGY_ORDERS_BASE_URL=\"http://orders.example.com:9000\"" in content
    assert "STRATEGY_ORDERS_TIMEOUT=15.5" in content
    assert "STRATEGY_ORDERS_CHANNEL_PREFIX=\"strategy.\"" in content
    assert "STRATEGY_ORDERS_STATUS_CHANNEL=\"orders.status.dev\"" in content
    assert "STRATEGY_ORDERS_FILL_CHANNEL=\"orders.fill.dev\"" in content
