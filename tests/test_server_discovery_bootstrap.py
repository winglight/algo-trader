import pytest

from src.server.application import (
    _resolve_discovered_managed_services,
    _resolve_optional_discovery_service_names,
    _wait_for_redis_manager_ready,
)
from src.server.config import AppSettings
from src.server.config import ManagedServiceConfig, _merge_managed_services_with_discovery
from src.server.discovery import ServiceDiscovery, ServiceInstance


@pytest.mark.parametrize("name", ["simulation", "sim", "simulation-service", "sim_service"])
def test_retired_simulation_cannot_be_restored_as_a_managed_service(name):
    old_config = ManagedServiceConfig(name=name, health_url="http://retired:8111/healthz")
    instance = ServiceInstance(name=name, url="http://retired:8111")
    assert _merge_managed_services_with_discovery((old_config,), {name: instance}) == ()


def test_optional_discovery_names_always_include_agents(monkeypatch) -> None:
    monkeypatch.delenv("OPTIONAL_DISCOVERY_SERVICES", raising=False)

    settings = AppSettings(
        agents_service_url="http://agents-service:8123",
        audit_service_url="http://audit-service:8112",
    )

    optional_names = _resolve_optional_discovery_service_names(settings)

    assert "agents" in optional_names


def test_optional_discovery_names_always_include_strategy_studio(monkeypatch) -> None:
    monkeypatch.delenv("OPTIONAL_DISCOVERY_SERVICES", raising=False)

    settings = AppSettings(
        strategy_studio_service_url="http://strategy-studio-service:8112",
    )

    optional_names = _resolve_optional_discovery_service_names(settings)

    assert "strategy-studio" in optional_names


def test_optional_discovery_names_include_compose_optional_services(monkeypatch) -> None:
    monkeypatch.delenv("OPTIONAL_DISCOVERY_SERVICES", raising=False)

    optional_names = _resolve_optional_discovery_service_names(AppSettings())

    assert {"broker-runner", "screeners", "strategy-spec"} <= optional_names


@pytest.mark.asyncio
async def test_managed_services_are_populated_from_all_registry_entries() -> None:
    class _Discovery(ServiceDiscovery):
        async def get_service(self, name: str):
            return None

        async def list_services(self):
            return {
                "screeners": ServiceInstance(
                    name="screeners", url="http://screeners-service:8116"
                )
            }

    managed, discovered = await _resolve_discovered_managed_services(
        settings=AppSettings(),
        service_discovery=_Discovery(),
        discovery_snapshot={"queried": ()},
    )

    assert discovered["screeners"].url == "http://screeners-service:8116"
    assert [(service.name, service.health_url) for service in managed] == [
        ("screeners", "http://screeners-service:8116/healthz")
    ]


@pytest.mark.asyncio
async def test_wait_for_redis_manager_ready_retries_until_client_is_available(
    monkeypatch,
) -> None:
    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr("src.server.application.asyncio.sleep", _fake_sleep)

    class _DummyRedisManager:
        def __init__(self) -> None:
            self.ensure_calls = 0
            self.client_calls = 0

        async def ensure_connected(self) -> bool:
            self.ensure_calls += 1
            return self.ensure_calls >= 2

        async def get_client(self) -> object:
            self.client_calls += 1
            if self.client_calls == 1:
                raise RuntimeError("client not ready")
            return object()

    manager = _DummyRedisManager()

    await _wait_for_redis_manager_ready(
        manager,
        retry_delay=0.25,
        client_retry_delay=0.1,
    )

    assert manager.ensure_calls == 3
    assert manager.client_calls == 2
    assert sleep_calls == [0.25, 0.1]
