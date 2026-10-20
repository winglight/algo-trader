"""Collector discovery lifecycle against the real SDK registry implementations."""
import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from tools.service_watchdog import (
    CollectorConfig,
    EventCollector,
    _flush_collector_events,
)


class Registry:
    def __init__(self):
        self.rows = {}
        self.closed = False
        self.writes = 0
        self.unavailable = False
        self.changes = []

    def pipeline(self, *, transaction):
        assert transaction
        registry = self
        class Pipeline:
            def __init__(self): self.commands = []
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def hset(self, *args): self.commands.append(('hset',args,{}))
            def hdel(self, *args): self.commands.append(('hdel',args,{}))
            def xadd(self, *args, **kwargs): self.commands.append(('xadd',args,kwargs))
            async def execute(self):
                for method, args, kwargs in self.commands:
                    await getattr(registry, method)(*args, **kwargs)
        return Pipeline()

    async def xadd(self, key, fields, **kwargs):
        self.changes.append((key,fields))

    async def ping(self):
        return True

    async def hset(self, key, name, value):
        if self.unavailable:
            raise ConnectionError("registry unavailable")
        self.rows[name] = value
        self.writes += 1

    async def hget(self, key, name):
        return self.rows.get(name)

    async def hdel(self, key, name):
        self.rows.pop(name, None)

    async def close(self):
        self.closed = True


def collector(tmp_path, **changes):
    config = CollectorConfig(
        enabled=True, host="0.0.0.0", port=8110, max_buffer=100,
        flush_batch_size=10, forward_timeout=0.2, audit_service_url="",
        queue_path=str(tmp_path / "queue.jsonl"), auth_token=None,
    )
    result = EventCollector(replace(config, **changes))
    # Unit tests don't need an externally bound port; start_discovery requires
    # the HTTP listener to have successfully started before advertisement.
    result._server = SimpleNamespace(server_address=(result._config.host, 8110))
    return result


def setup_registry(monkeypatch):
    from redis import asyncio as redis_asyncio
    registry = Registry()
    monkeypatch.setenv("REDIS_URL", "redis://registry:6379/2")
    monkeypatch.setattr(redis_asyncio, "from_url", lambda *a, **kw: registry)
    return registry


def test_collector_registration_heartbeat_cleanup(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda: True)
    item = collector(tmp_path)

    async def run():
        item.start_discovery()
        assert registry.writes == 0  # Network work never blocks startup.
        item._registrar._config.heartbeat_interval = 0.01
        await item._registration_task
        registration = json.loads(registry.rows["audit-collector"])
        assert registration["url"] == "http://service-watchdog:8110"
        assert registration["metadata"]["config"]["rest"]["base_url"] == registration["url"]
        assert registration["metadata"]["health_path"] == registration["metadata"]["audit_collector"]["health_path"] == "/watchdog/collect/healthz"
        assert registration["metadata"]["audit_collector"] == {
            "version": 1, "events_path": "/watchdog/collect/events",
            "stats_path": "/watchdog/collect/stats", "health_path": "/watchdog/collect/healthz",
        }
        await asyncio.sleep(0.04)
        assert registry.writes > 1
        await item.stop_discovery()
        assert "audit-collector" not in registry.rows
        assert registry.closed
        assert item._registration_task is None
    asyncio.run(run())


def test_collector_registration_recovers_after_initial_failure(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    registry.unavailable = True
    item = collector(tmp_path)

    async def run():
        item.start_discovery()
        item._registrar._config.heartbeat_interval = 0.01
        await item._registration_task
        assert "audit-collector" not in registry.rows
        registry.unavailable = False
        await asyncio.sleep(0.04)
        assert "audit-collector" in registry.rows
        await item.stop_discovery()
    asyncio.run(run())


def test_collector_addresses_follow_runtime_convention(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)

    async def run():
        for docker, host, expected in [(False, "0.0.0.0", "127.0.0.1"), (True, "10.1.2.3", "10.1.2.3")]:
            monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda docker=docker: docker)
            item = collector(tmp_path, host=host)
            item.start_discovery()
            await item._registration_task
            assert json.loads(registry.rows["audit-collector"])["url"] == f"http://{expected}:8110"
            await item.stop_discovery()
    asyncio.run(run())


def test_collector_discovery_disabled_and_no_listener(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    disabled = collector(tmp_path, enabled=False)
    disabled.start_discovery()  # Works even without an event loop.
    stopped = collector(tmp_path)
    stopped._server = None
    stopped.start_discovery()
    assert disabled._registration_task is None
    assert stopped._registration_task is None
    assert not registry.rows


def test_collector_discovers_ingest_and_refreshes_after_failure(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    item = collector(tmp_path)
    def register(host):
        registry.rows["audit"] = json.dumps({"url": f"http://{host}:8109", "status": "online", "updated_at": datetime.now(UTC).isoformat(), "metadata": {
            "audit_ingest": {"version": 1, "events_path": "/custom/ingest"},
        }})
    register("audit-one")
    seen = []
    def fail(request, **kwargs):
        seen.append(request.full_url)
        raise ConnectionError("unavailable")
    monkeypatch.setattr("tools.service_watchdog.urllib_request.urlopen", fail)
    item.enqueue_many([{"event_id": "e1", "event_name": "test", "service": "orders"}])

    async def run():
        item.start_discovery()
        await item._registration_task
        assert await item.resolve_audit_endpoint() == "http://audit-one:8109/custom/ingest"
        await _flush_collector_events(item)
        assert item.queue_size() == 1
        register("audit-two")
        assert await item.resolve_audit_endpoint() == "http://audit-two:8109/custom/ingest"
        assert seen == ["http://audit-one:8109/custom/ingest"]
        assert item.stats()["forward_failures"] == 1
        await item.stop_discovery()
    asyncio.run(run())


def test_explicit_ingest_override_wins(monkeypatch, tmp_path):
    setup_registry(monkeypatch)
    item = collector(tmp_path, audit_service_url="http://manual:8109")
    async def run():
        item.start_discovery()
        await item._registration_task
        async def unexpected(*args):
            raise AssertionError("explicit override must not query discovery")
        item._audit_discovery.get_service = unexpected
        assert await item.resolve_audit_endpoint() == "http://manual:8109/audit/events/ingest"
        await item.stop_discovery()
    asyncio.run(run())


def test_real_http_listener_is_advertised_and_resolvable(monkeypatch, tmp_path):
    from urllib.request import urlopen

    from ati_shared_sdk.common.audit_discovery import resolve_audit_endpoint
    registry = setup_registry(monkeypatch)
    monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda: False)
    item = collector(tmp_path, host="127.0.0.1", port=0)
    item._server = None
    item.start()

    async def run():
        item.start_discovery()
        try:
            await item._registration_task
            instance = await item._audit_discovery.get_service("audit-collector")
            endpoint = resolve_audit_endpoint(instance, "audit_collector", "health_path")
            assert endpoint is not None
            assert f":{item._server.server_address[1]}/" in endpoint.url
            def read_health():
                with urlopen(endpoint.url, timeout=1) as response:
                    return json.load(response)
            assert (await asyncio.to_thread(read_health))["collector_enabled"] is True
        finally:
            await item.stop_discovery()
    try:
        asyncio.run(run())
    finally:
        item.stop()
    assert registry.closed


def test_missing_ingest_preserves_queue_until_registration(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    item = collector(tmp_path)
    item.enqueue_many([{"event_id": "e-late", "event_name": "test", "service": "orders"}])
    class Response:
        status = 200
        def getcode(self): return 200
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *args): return None
    monkeypatch.setattr("tools.service_watchdog.urllib_request.urlopen", lambda *a, **kw: Response())

    async def run():
        item.start_discovery()
        await item._registration_task
        await _flush_collector_events(item)
        assert item.queue_size() == 1
        assert item.stats()["forward_failures"] == 1
        registry.rows["audit"] = json.dumps({"url": "http://late-audit:8109", "updated_at": datetime.now(UTC).isoformat(), "metadata": {
            "audit_ingest": {"version": 1, "events_path": "/audit/events/ingest"},
        }})
        item._audit_resolver._last_refresh = 0  # Simulate the 5-second cache expiry.
        await _flush_collector_events(item)
        assert item.queue_size() == 0
        assert item.stats()["forwarded"] == 1
        await item.stop_discovery()
    asyncio.run(run())


def test_slow_discovery_is_bounded_and_shutdown_cancels_registration(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    item = collector(tmp_path)

    async def blocked_ping():
        await asyncio.Event().wait()
    registry.ping = blocked_ping

    async def run():
        item.start_discovery()
        # In-flight initial registration must not prevent shutdown, even if the
        # dependency is unresponsive. Discovery itself also has an outer bound.
        assert await asyncio.wait_for(item.resolve_audit_endpoint(), timeout=0.4) == ""
        assert not item._registration_task.done()
        await asyncio.wait_for(item.stop_discovery(), timeout=2)
        assert item._registration_task is None
        assert registry.writes == 0
    asyncio.run(run())


def test_shipped_profiles_and_generated_defaults_use_audit_discovery(monkeypatch):
    from pathlib import Path

    from scripts.env import generate_service_watchdog_env
    from scripts.env._env_shared import load_env_file
    from tools.service_watchdog import _build_collector_config_from_env

    root = Path(__file__).resolve().parents[1]
    for filename in ("service_watchdog.env.example", "service_watchdog_ghcr.env.example", "service_watchdog_public.env.example"):
        values = load_env_file(root / "config" / filename)
        assert not values.get("AUDIT_SERVICE_URL")
        assert not values.get("SERVICE_WATCHDOG_AUDIT_URL")
        assert _build_collector_config_from_env(values).audit_service_url == ""
    monkeypatch.setattr(generate_service_watchdog_env, "load_shared_env_values", lambda *a, **kw: {})
    generated = generate_service_watchdog_env._default_content()
    assert "AUDIT_SERVICE_URL=\n" in generated
    assert "AUDIT_SERVICE_URL=http" not in generated


def test_ingest_invalid_registration_clears_cache_and_recovers(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    item = collector(tmp_path)
    def registration(**changes):
        value = {"url": "http://audit:8109", "status": "online", "updated_at": datetime.now(UTC).isoformat(), "metadata": {
            "audit_ingest": {"version": 1, "events_path": "/audit/events/ingest"},
        }}
        value.update(changes)
        return json.dumps(value)

    async def run():
        item.start_discovery()
        await item._registration_task
        for invalid in (None, registration(status="offline"), registration(updated_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat()), registration(metadata={})):
            registry.rows["audit"] = registration()
            item._audit_resolver._last_refresh = 0
            assert await item.resolve_audit_endpoint() == "http://audit:8109/audit/events/ingest"
            if invalid is None:
                del registry.rows["audit"]
            else:
                registry.rows["audit"] = invalid
            item._audit_resolver._last_refresh = 0
            assert await item.resolve_audit_endpoint() == ""
            assert item.audit_endpoint == ""
        registry.rows["audit"] = registration(url="http://recovered:8109")
        item._audit_resolver._last_refresh = 0
        assert await item.resolve_audit_endpoint() == "http://recovered:8109/audit/events/ingest"
        async def blocked(*args):
            await asyncio.Event().wait()
        item._audit_discovery.get_service = blocked
        item._audit_resolver._last_refresh = 0
        assert await item.resolve_audit_endpoint() == ""
        assert item.audit_endpoint == ""
        assert await item.resolve_audit_endpoint() == ""
        await item.stop_discovery()
    asyncio.run(run())


def test_shared_connection_loading_and_custom_registry_key(monkeypatch, tmp_path):
    import tools.service_watchdog as watchdog
    from redis import asyncio as redis_asyncio

    class HashRegistry(Registry):
        async def hset(self, key, name, value):
            self.rows[(key, name)] = value
        async def hget(self, key, name):
            return self.rows.get((key, name))
        async def hdel(self, key, name):
            self.rows.pop((key, name), None)

    registry = HashRegistry()
    monkeypatch.setattr(redis_asyncio, "from_url", lambda *a, **kw: registry)
    for key in ("REDIS_URL", "SERVICE_DISCOVERY_REGISTRY_KEY", "AUDIT_SERVICE_REGISTRY_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(watchdog, "_PROJECT_ROOT", str(tmp_path))
    (tmp_path / ".env").write_text('REDIS_URL="redis://shared-redis:6379/3"\nSERVICE_DISCOVERY_REGISTRY_KEY=custom:registry\nUNRELATED_SECRET=not-loaded\nAUDIT_SERVICE_URL=http://do-not-load:8109\n')
    assert watchdog._collector_registry_environment() == {
        "REDIS_URL": "redis://shared-redis:6379/3", "SERVICE_DISCOVERY_REGISTRY_KEY": "custom:registry", "AUDIT_SERVICE_REGISTRY_KEY": "",
    }

    async def verify(audit_key):
        item = collector(tmp_path)
        item.start_discovery()
        await item._registration_task
        assert ("custom:registry", "audit-collector") in registry.rows
        assert ("private:audit", "audit-collector") not in registry.rows
        assert item._registrar._config.registry_key == "custom:registry"
        assert item._audit_discovery._registry_key == audit_key
        registry.rows[(audit_key, "audit")] = json.dumps({
            "url": "http://correct-audit:8109", "status": "online",
            "updated_at": datetime.now(UTC).isoformat(),
            "metadata": {"audit_ingest": {"version": 1, "events_path": "/ingest"}},
        })
        assert await item.resolve_audit_endpoint() == "http://correct-audit:8109/ingest"
        await item.stop_discovery()
        assert ("custom:registry", "audit-collector") not in registry.rows
        registry.rows.clear()

    asyncio.run(verify("custom:registry"))
    # An intentionally separate audit registry must never move the collector
    # away from the shared key used by its producers and stats consumer.
    monkeypatch.setenv("AUDIT_SERVICE_REGISTRY_KEY", "private:audit")
    asyncio.run(verify("private:audit"))
    monkeypatch.setenv("REDIS_URL", "redis://override:6379/4")
    monkeypatch.setenv("SERVICE_DISCOVERY_REGISTRY_KEY", "override:registry")
    assert watchdog._collector_registry_environment() == {
        "REDIS_URL": "redis://override:6379/4", "SERVICE_DISCOVERY_REGISTRY_KEY": "override:registry", "AUDIT_SERVICE_REGISTRY_KEY": "private:audit",
    }


def test_ghcr_watchdog_mounts_existing_shared_connection_file():
    from pathlib import Path

    import yaml
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker" / "docker-compose.ghcr.yml").read_text())
    service = compose["services"]["service-watchdog"]
    assert "../.env:/app/.env:ro" in service["volumes"]
    # Role advertisement and compose inventory must not override shared connections.
    assert not {"REDIS_URL", "AUDIT_SERVICE_URL", "SERVICE_DISCOVERY_REGISTRY_KEY"} & service.get("environment", {}).keys()
    assert [entry["path"] for entry in service["env_file"]] == [
        "../config/service_watchdog_ghcr.env.example", "../config/service_watchdog_ghcr.env",
    ]


def test_unreadable_shared_file_preserves_explicit_connection(monkeypatch):
    from tools.service_watchdog import _collector_registry_environment

    def unavailable(*args):
        raise PermissionError("unreadable")
    monkeypatch.setattr("ati_shared_sdk.common.env_shared.load_env_file", unavailable)
    monkeypatch.setenv("REDIS_URL", "redis://explicit:6379")
    assert _collector_registry_environment()["REDIS_URL"] == "redis://explicit:6379"



def test_packaged_watchdog_discovery_never_imports_source_scripts(monkeypatch, tmp_path):
    """Cloud image ships tools + SDK, not the Runtime scripts package."""
    import builtins
    original_import = builtins.__import__
    def packaged_import(name, *args, **kwargs):
        if name == "scripts" or name.startswith("scripts."):
            raise ModuleNotFoundError("No module named 'scripts'")
        return original_import(name, *args, **kwargs)
    registry = setup_registry(monkeypatch)
    monkeypatch.setattr(builtins, "__import__", packaged_import)
    async def run():
        item = collector(tmp_path)
        item.start_discovery()
        assert item._registration_task is not None
        await item._registration_task
        assert registry.writes > 0
        await item.stop_discovery()
        assert registry.closed
    asyncio.run(run())


def test_collector_environment_failure_does_not_abort_watchdog(monkeypatch, tmp_path, capsys):
    def unavailable():
        raise ModuleNotFoundError("unexpected optional dependency")
    monkeypatch.setattr("tools.service_watchdog._collector_registry_environment", unavailable)
    item = collector(tmp_path)
    item.start_discovery()
    assert item._registration_task is None
    assert "collector discovery initialization failed: ModuleNotFoundError" in capsys.readouterr().out


def test_top_level_registry_health_path_reaches_real_collector_listener(monkeypatch, tmp_path):
    """The generic health probe must use the route the collector actually serves."""
    from urllib.error import HTTPError
    from urllib.request import urlopen

    import pytest
    from tools.service_watchdog import COLLECTOR_HEALTH_PATH

    registry = setup_registry(monkeypatch)
    monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda: False)
    monkeypatch.setattr(
        "tools.service_watchdog._collector_registry_environment",
        lambda: {
            "REDIS_URL": "redis://synthetic:6379/0",
            "SERVICE_DISCOVERY_REGISTRY_KEY": "review:registry",
            "AUDIT_SERVICE_REGISTRY_KEY": "review:registry",
        },
    )
    item = collector(tmp_path, host="127.0.0.1", port=0)
    item._server = None
    item.start()

    async def run():
        item.start_discovery()
        try:
            await item._registration_task
            registration = json.loads(registry.rows["audit-collector"])
            metadata = registration["metadata"]
            assert metadata["health_path"] == metadata["audit_collector"]["health_path"] == COLLECTOR_HEALTH_PATH

            def verify_health_paths():
                with urlopen(registration["url"] + metadata["health_path"], timeout=1) as response:
                    assert response.status == 200
                    assert json.load(response)["collector_enabled"] is True
                with pytest.raises(HTTPError) as rejected:
                    urlopen(registration["url"] + "/healthz", timeout=1)
                assert rejected.value.code == 404

            await asyncio.to_thread(verify_health_paths)
        finally:
            await item.stop_discovery()

    try:
        asyncio.run(run())
    finally:
        item.stop()
    assert registry.closed



def test_watchdog_roles_register_independently_and_clean_up(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    monkeypatch.setattr("tools.service_watchdog._collector_docker_runtime", lambda: True)

    async def run():
        monkeypatch.setenv("WATCHDOG_SERVICE_GROUP", "cloud")
        cloud = collector(tmp_path / "cloud")
        cloud.start_discovery()
        await cloud._registration_task
        monkeypatch.setenv("WATCHDOG_SERVICE_GROUP", "algo_trading")
        trading = collector(tmp_path / "trading")
        trading.start_discovery()
        await trading._registration_task
        for name, group, host in [("cloud-service-watchdog", "cloud", "cloud-service-watchdog"),
                                  ("algo-trader-service-watchdog", "algo_trading", "service-watchdog")]:
            row = json.loads(registry.rows[name])
            assert row["status"] == "online"
            assert row["url"] == f"http://{host}:8110"
            assert row["metadata"]["watchdog"] == {"version": 1, "group": group,
                                                   "inventory_path": "/watchdog/containers"}
            assert row["metadata"]["health_path"] == "/watchdog/collect/healthz"
        await cloud.stop_discovery()
        assert "cloud-service-watchdog" not in registry.rows
        assert "algo-trader-service-watchdog" in registry.rows
        await trading.stop_discovery()
        assert "algo-trader-service-watchdog" not in registry.rows
    asyncio.run(run())


def test_watchdog_registration_recovers_and_refreshes_address(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)
    registry.unavailable = True
    monkeypatch.setenv("WATCHDOG_SERVICE_GROUP", "algo_trading")
    monkeypatch.setenv("WATCHDOG_SERVICE_REGISTRY_URL", "http://watchdog-one:8110")
    item = collector(tmp_path)

    async def run():
        item.start_discovery()
        item._watchdog_registrar._config.heartbeat_interval = 0.01
        await item._registration_task
        assert "algo-trader-service-watchdog" not in registry.rows
        registry.unavailable = False
        await asyncio.sleep(0.04)
        assert json.loads(registry.rows["algo-trader-service-watchdog"])["url"] == "http://watchdog-one:8110"
        await item.stop_discovery()
        monkeypatch.setenv("WATCHDOG_SERVICE_REGISTRY_URL", "http://watchdog-two:8110")
        item.start_discovery()
        await item._registration_task
        assert json.loads(registry.rows["algo-trader-service-watchdog"])["url"] == "http://watchdog-two:8110"
        await item.stop_discovery()
    asyncio.run(run())


def test_watchdog_invalid_registration_does_not_break_collector(monkeypatch, tmp_path):
    registry = setup_registry(monkeypatch)

    async def run():
        for url in ["http://0.0.0.0:8110", "http://user:secret@host", "file:///tmp/a", "http://host/path", "http://host?token=x"]:
            monkeypatch.setenv("WATCHDOG_SERVICE_REGISTRY_URL", url)
            item = collector(tmp_path)
            item.start_discovery()
            await item._registration_task
            assert "audit-collector" in registry.rows
            assert "algo-trader-service-watchdog" not in registry.rows
            await item.stop_discovery()
    asyncio.run(run())


def test_trading_compose_watchdog_role_contract():
    from pathlib import Path
    import yaml
    root = Path(__file__).resolve().parents[1]
    for name in ("docker-compose.yml", "docker-compose.ghcr.yml"):
        body = yaml.safe_load((root / "docker" / name).read_text())
        env = body["services"]["service-watchdog"]["environment"]
        assert env["WATCHDOG_SERVICE_GROUP"] == "algo_trading"
        assert env["WATCHDOG_SERVICE_REGISTRY_URL"] == "http://service-watchdog:8110"
