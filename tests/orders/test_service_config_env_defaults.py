from pathlib import Path

import pytest

from src.orders import config as orders_config


def test_orders_env_example_overrides_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "orders_service.env.example"
    env_file.write_text(
        "\n".join(
            (
                "ORDERS_REDIS_STATUS_CHANNEL=qa.orders.status",
                "ORDERS_SERVICE_REGISTRY_PORT=9101",
                "ORDERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS=5",
            )
        )
        + "\n",
        encoding="utf-8",
    )

    orders_config._load_orders_env_defaults.cache_clear()
    monkeypatch.setattr(orders_config, "_ORDERS_ENV_PATH", env_file)

    try:
        settings = orders_config.load_orders_settings({})
        assert settings.redis_status_channel == "qa.orders.status"
        assert settings.service_registry_port == 9101
        assert settings.service_registry_registration_attempts == 5
    finally:
        orders_config._load_orders_env_defaults.cache_clear()
