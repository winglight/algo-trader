from __future__ import annotations

from pathlib import Path

from scripts import _env_shared
from scripts.generate_strategy_env import generate_strategy_env


def test_strategy_env_omits_cross_service_defaults(
    tmp_path: Path, monkeypatch
) -> None:
    """Generated env files should surface StrategyServiceSettings-derived values."""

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

    assert "ORDERS_SERVICE_URL" not in content
    assert "ORDERS_SERVICE_TIMEOUT" not in content
    assert "ORDERS_REDIS_CHANNEL_PREFIX" not in content
    assert "ORDERS_REDIS_STATUS_CHANNEL" not in content
    assert "ORDERS_REDIS_FILL_CHANNEL" not in content

    # StrategyServiceSettings-derived defaults should still be present.
    assert "STRATEGY_ORDERS_BASE_URL" in content
