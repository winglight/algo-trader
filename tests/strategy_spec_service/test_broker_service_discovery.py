from __future__ import annotations

import pytest

from ati_shared_sdk.common.discovery import ServiceInstance
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from src.strategy_spec_service.application import _resolve_bootstrapped_service


class _Discovery:
    async def get_service(self, name: str) -> ServiceInstance | None:
        if name != "broker-runner":
            return None
        return ServiceInstance(
            name=name,
            url="http://broker-runner-service:8115",
        )


class _DeferredBootstrap:
    def __init__(self) -> None:
        self.discovery: _Discovery | None = None
        self.ensure_calls = 0

    async def ensure_once(self) -> bool:
        self.ensure_calls += 1
        self.discovery = _Discovery()
        return True


@pytest.mark.asyncio
async def test_broker_resolver_uses_discovery_initialized_after_construction() -> None:
    bootstrap = _DeferredBootstrap()

    async def _resolve(service_name: str) -> ServiceInstance | None:
        return await _resolve_bootstrapped_service(  # type: ignore[arg-type]
            bootstrap,
            service_name,
        )

    resolver = ServiceConfigResolver(
        "broker-runner",
        resolver=_resolve,
        explicit_base_url="http://127.0.0.1:8115",
    )

    config = await resolver.resolve(force=True)

    assert bootstrap.ensure_calls == 1
    assert config.base_url == "http://broker-runner-service:8115"
