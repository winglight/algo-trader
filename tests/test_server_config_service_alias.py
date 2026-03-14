from src.server.config import (
    _merge_managed_services_with_discovery,
    _service_url_from_discovery,
)
from src.server.discovery import ServiceInstance
from src.server.services import ManagedServiceConfig


def test_merge_managed_services_keeps_distinct_service_names() -> None:
    base = (
        ManagedServiceConfig(
            name="market-data",
            health_url=None,
            restart_command=("./scripts/run/backend.sh", "restart", "market-data"),
        ),
    )
    discovered = {
        "market_data": ServiceInstance(name="market_data", url="http://127.0.0.1:8102"),
    }

    merged = _merge_managed_services_with_discovery(base, discovered)

    assert len(merged) == 2
    assert merged[0].name == "market-data"
    assert merged[0].health_url is None
    assert merged[1].name == "market_data"
    assert merged[1].health_url == "http://127.0.0.1:8102/healthz"


def test_service_url_from_discovery_requires_exact_name_match() -> None:
    discovered = {
        "market_data": ServiceInstance(name="market_data", url="http://127.0.0.1:8102"),
    }

    resolved = _service_url_from_discovery("market-data", discovered, fallback=None)

    assert resolved is None
