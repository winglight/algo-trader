"""The real health consumer must probe the collector's registered endpoint."""
import asyncio
from dataclasses import replace
import json

import pytest

from src.server.config import _config_from_discovery, _merge_managed_service_config
from src.server.discovery import RedisServiceDiscovery, ServiceInstance, build_service_url
from src.server.services import (
    ManagedServiceConfig, ServiceDefinition, ServiceHealthChecker, ServiceRegistry,
)
from tools.service_watchdog import COLLECTOR_HEALTH_PATH, CollectorConfig, EventCollector


@pytest.mark.parametrize("serialized", [False, True])
def test_explicit_health_path_is_not_shadowed_by_generic_rest_base_url(serialized):
    base = "http://service-watchdog:8110"
    config = {"rest": {"base_url": base}}
    instance = ServiceInstance(name="audit-collector", url=base, metadata={
        "health_path": COLLECTOR_HEALTH_PATH, "config": repr(config) if serialized else config})
    assert build_service_url(instance) == base
    assert _config_from_discovery("audit-collector", instance).health_url == base + COLLECTOR_HEALTH_PATH
    assert _merge_managed_service_config(ManagedServiceConfig(name="audit-collector"), instance).health_url == base + COLLECTOR_HEALTH_PATH


def test_remote_address_keeps_the_requested_health_path():
    instance = ServiceInstance(name="audit-collector", url="http://service-watchdog:8110", metadata={
        "remote_ip": "127.0.0.2", "health_path": COLLECTOR_HEALTH_PATH,
        "config": {"rest": {"base_url": "http://service-watchdog:8110"}}})
    assert build_service_url(instance) == "http://127.0.0.2:8110"
    assert _config_from_discovery("audit-collector", instance).health_url == "http://127.0.0.2:8110" + COLLECTOR_HEALTH_PATH


def test_absolute_health_endpoint_and_explicit_configured_probe_are_preserved():
    instance = ServiceInstance(name="audit-collector", url="http://service-watchdog:8110", metadata={
        "health_url": "http://health-owner:8110/ready", "health_path": COLLECTOR_HEALTH_PATH,
        "config": {"rest": {"base_url": "http://service-watchdog:8110"}}})
    assert _config_from_discovery("audit-collector", instance).health_url == "http://health-owner:8110/ready"
    configured = ManagedServiceConfig(name="audit-collector", health_url="http://operator-owner:8110/probe")
    assert _merge_managed_service_config(configured, instance).health_url == configured.health_url


def test_service_without_endpoint_uses_health_default_at_the_discovered_base():
    instance = ServiceInstance(name="orders", url="http://legacy-name:8101", metadata={
        "config": {"rest": {"base_url": "http://orders-service:8101"}}})
    assert build_service_url(instance) == "http://orders-service:8101"
    assert _config_from_discovery("orders", instance).health_url == "http://orders-service:8101/healthz"


def test_real_collector_registration_through_discovery_config_and_http_health_aggregation(monkeypatch, tmp_path):
    from redis import asyncio as redis_asyncio

    class Registry:
        def __init__(self):
            self.rows = {}
        async def ping(self): return True
        async def hset(self, key, name, value): self.rows[name] = value
        async def hget(self, key, name): return self.rows.get(name)
        async def hgetall(self, key): return dict(self.rows)
        async def hdel(self, key, name): self.rows.pop(name, None)
        async def close(self): pass

    registry = Registry()
    monkeypatch.setattr(redis_asyncio, "from_url", lambda *args, **kwargs: registry)
    monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda: False)
    monkeypatch.setattr("tools.service_watchdog._collector_registry_environment", lambda: {
        "REDIS_URL": "redis://test-registry:6379/0", "SERVICE_DISCOVERY_REGISTRY_KEY": "test:registry",
        "AUDIT_SERVICE_REGISTRY_KEY": "test:registry"})
    collector = EventCollector(CollectorConfig(enabled=True, host="127.0.0.1", port=0,
        max_buffer=100, flush_batch_size=10, forward_timeout=.5, audit_service_url="",
        queue_path=str(tmp_path / "queue.jsonl"), auth_token=None))
    collector.start()

    async def run():
        collector.start_discovery()
        try:
            await collector._registration_task
            raw = json.loads(registry.rows["audit-collector"])
            assert raw["metadata"]["config"]["rest"]["base_url"] == raw["url"]
            assert raw["metadata"]["health_path"] == raw["metadata"]["audit_collector"]["health_path"] == COLLECTOR_HEALTH_PATH
            discovery = RedisServiceDiscovery(collector._discovery_manager, registry_key="test:registry")
            instance = await discovery.get_service("audit-collector")
            config = _config_from_discovery("audit-collector", instance)
            health = ServiceHealthChecker(ServiceRegistry((ServiceDefinition.from_config(config),)), timeout=1)
            correct = (await health.check_all())[0]
            # Compare actual consumer output, not url+metadata path concatenation.
            assert correct.service.health_url == raw["url"] + COLLECTOR_HEALTH_PATH
            assert correct.status == "online" and correct.healthy and correct.status_code == 200
            for bad_url in (raw["url"], raw["url"] + "/healthz"):
                wrong = await health.check(replace(ServiceDefinition.from_config(config), health_url=bad_url))
                assert wrong.status == "degraded" and wrong.status_code == 404 and not wrong.healthy
                assert "404" in wrong.error
            # Registry status never turns a failed HTTP probe green.
            assert instance.status == "online"
        finally:
            await collector.stop_discovery()
    try:
        asyncio.run(run())
    finally:
        collector.stop()
