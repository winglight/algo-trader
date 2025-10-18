from __future__ import annotations

from src.server.config import _config_from_discovery, _merge_managed_service_config
from src.server.discovery import ServiceInstance
from src.server.services import ManagedServiceConfig


def test_merge_managed_service_config_defaults_healthz_endpoint() -> None:
    config = ManagedServiceConfig(name="orders")
    instance = ServiceInstance(name="orders", url="http://orders.internal:8101")

    merged = _merge_managed_service_config(config, instance)

    assert merged.health_url == "http://orders.internal:8101/healthz"


def test_config_from_discovery_defaults_healthz_endpoint() -> None:
    instance = ServiceInstance(name="orders", url="http://orders.internal:8101")

    config = _config_from_discovery("orders", instance)

    assert config is not None
    assert config.health_url == "http://orders.internal:8101/healthz"
