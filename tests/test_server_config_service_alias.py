from src.server.config import (
    _merge_managed_services_with_discovery,
    _service_url_from_discovery,
    load_app_settings,
)
from src.server.discovery import ServiceInstance
from src.server.services import ManagedServiceConfig, ServiceDefinition, parse_managed_services


def test_app_managed_services_environment_is_ignored() -> None:
    settings = load_app_settings(
        env={"APP_MANAGED_SERVICES": "orders|http://orders-service:8101/healthz"}
    )

    assert settings.managed_services == ()


def test_merge_managed_services_uses_market_data_standard_name() -> None:
    base = (
        ManagedServiceConfig(
            name="market-data",
            health_url=None,
            restart_command=("./scripts/run/backend.sh", "restart", "market-data"),
        ),
    )
    discovered = {
        "market-data": ServiceInstance(name="market-data", url="http://127.0.0.1:8102"),
    }

    merged = _merge_managed_services_with_discovery(base, discovered)

    assert len(merged) == 1
    assert merged[0].name == "market-data"
    assert merged[0].health_url == "http://127.0.0.1:8102/healthz"
    assert merged[0].restart_command == (
        "./scripts/run/backend.sh",
        "restart",
        "market-data",
    )


def test_merge_managed_services_excludes_cloud_only_discovery_entries() -> None:
    discovered = {
        "market-data": ServiceInstance(name="market-data", url="http://127.0.0.1:8102"),
        "strategy-studio": ServiceInstance(name="strategy-studio", url="http://127.0.0.1:8112"),
        "agents": ServiceInstance(name="agents", url="http://127.0.0.1:8113"),
        "cloud-gateway": ServiceInstance(name="cloud-gateway", url="http://cloud-gateway:8200"),
        "cloud-platform": ServiceInstance(name="cloud-platform", url="http://cloud-platform:8201"),
        "cloud-waffo-payment": ServiceInstance(
            name="cloud-waffo-payment", url="http://cloud-waffo-payment:8205"
        ),
        "studio-market-data": ServiceInstance(
            name="studio-market-data", url="http://cloud-studio-market-data:8116"
        ),
    }

    merged = _merge_managed_services_with_discovery((), discovered)

    assert [service.name for service in merged] == ["market-data"]


def test_merge_managed_services_excludes_legacy_cloud_only_base_entries() -> None:
    base = (
        ManagedServiceConfig(name="strategy-studio", health_url="http://127.0.0.1:8112/healthz"),
        ManagedServiceConfig(name="agents", health_url="http://127.0.0.1:8113/healthz"),
        ManagedServiceConfig(name="risk", health_url="http://127.0.0.1:8103/healthz"),
    )

    merged = _merge_managed_services_with_discovery(base, {})

    assert [service.name for service in merged] == ["risk"]


def test_service_url_from_discovery_requires_exact_name_match() -> None:
    discovered = {
        "market-data": ServiceInstance(name="market-data", url="http://127.0.0.1:8102"),
    }

    resolved = _service_url_from_discovery("market-data", discovered, fallback=None)

    assert resolved == "http://127.0.0.1:8102"


def test_parse_docker_managed_service_metadata_requires_empty_log_field() -> None:
    parsed = parse_managed_services(
        "market-data|http://market-data-service:8102/healthz|||"
        "restart_mode=docker,docker_container=algo-trader-market-data,"
        "docker_host=unix:///var/run/docker.sock"
    )

    assert len(parsed) == 1
    service = ServiceDefinition.from_config(parsed[0])
    restart = service.get_restart_context()
    assert service.name == "market-data"
    assert service.log_path is None
    assert restart.available is True
    assert restart.mode == "docker"
    assert restart.docker_container == "algo-trader-market-data"


def test_legacy_installed_product_name_uses_current_brand() -> None:
    settings = load_app_settings(env={"APP_NAME": "Algo Trader Backend"})
    assert settings.app_name == "ATI Algotrading System · Local API"
    assert load_app_settings(env={"APP_NAME": "Custom runtime"}).app_name == "Custom runtime"
