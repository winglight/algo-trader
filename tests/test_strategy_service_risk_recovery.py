from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.strategy_service.application import (
    _configure_risk_client,
    _retry_risk_client_binding,
)


class _FakeManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def set_shared_dependencies(self, **kwargs: object) -> None:
        self.calls.append(dict(kwargs))


class _FakeRiskClient:
    def __init__(self, base_url: str, *, base_url_resolver=None) -> None:
        self.base_url = base_url
        self.base_url_resolver = base_url_resolver
        self.evaluations: list[object] = []

    def set_base_url_resolver(self, resolver) -> None:
        self.base_url_resolver = resolver

    async def create_exit_intent(self, payload) -> dict[str, object]:
        return {"payload": payload}

    async def evaluate_order(self, payload) -> dict[str, object]:
        self.evaluations.append(payload)
        return {"permitted": True, "reason": None, "events": []}


class _FakeEndpoint:
    def __init__(self) -> None:
        self.url: str | None = None

    async def resolve(self) -> str | None:
        return self.url


@pytest.mark.asyncio
async def test_configure_risk_client_recovers_binding_when_endpoint_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.strategy_service.application.RiskServiceClient",
        _FakeRiskClient,
    )

    app = SimpleNamespace(state=SimpleNamespace(risk_client="stale"))
    manager = _FakeManager()
    resources = SimpleNamespace(
        risk_client=None,
        shared_dependencies={"existing": "value", "risk_evaluator": object()},
        order_executor=SimpleNamespace(_risk_evaluator="stale", _exit_intent_recorder=None),
        manager=manager,
        stop_handler=SimpleNamespace(_exit_intent_recorder=None),
        risk_config_resolver=None,
    )
    settings = SimpleNamespace(
        risk_service_base_url=None,
        risk_service_name="risk",
    )
    risk_endpoint = _FakeEndpoint()
    resolver_marker = object()

    async def _resolve_endpoint_url(endpoint: object | None, fallback: str | None) -> str | None:
        assert endpoint is risk_endpoint
        return risk_endpoint.url or fallback

    bound = await _configure_risk_client(
        app=app,
        resources=resources,
        settings=settings,
        risk_endpoint=risk_endpoint,
        risk_config_resolver=resolver_marker,
        resolve_endpoint_url=_resolve_endpoint_url,
    )

    assert bound is False
    assert app.state.risk_client is None
    assert "risk_evaluator" not in resources.shared_dependencies
    assert resources.order_executor._risk_evaluator is None

    risk_endpoint.url = "http://risk-service:8103"
    rebound = await _configure_risk_client(
        app=app,
        resources=resources,
        settings=settings,
        risk_endpoint=risk_endpoint,
        risk_config_resolver=resolver_marker,
        resolve_endpoint_url=_resolve_endpoint_url,
    )

    assert rebound is True
    assert isinstance(resources.risk_client, _FakeRiskClient)
    assert app.state.risk_client is resources.risk_client
    assert resources.risk_config_resolver is resolver_marker
    assert callable(resources.shared_dependencies["risk_evaluator"])
    assert resources.order_executor._risk_evaluator is resources.shared_dependencies["risk_evaluator"]
    assert callable(resources.order_executor._exit_intent_recorder)
    assert callable(resources.stop_handler._exit_intent_recorder)

    submission = SimpleNamespace(
        raw_payload={"current_position": "2", "account_equity": "100000"},
        symbol="MNQ",
        side=SimpleNamespace(value="BUY"),
        quantity=1,
    )
    result = await resources.shared_dependencies["risk_evaluator"]("strategy-1", submission)

    assert result["permitted"] is True
    assert len(resources.risk_client.evaluations) == 1
    payload = resources.risk_client.evaluations[0]
    assert payload.symbol == "MNQ"
    assert payload.side == "BUY"
    assert payload.quantity == 1.0
    assert payload.current_position == 2.0
    assert payload.account_equity == 100000.0
    assert manager.calls[-1]["existing"] == "value"
    assert "risk_evaluator" in manager.calls[-1]


@pytest.mark.asyncio
async def test_retry_risk_client_binding_retries_until_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    async def _bind_risk_client() -> bool:
        nonlocal attempts
        attempts += 1
        return attempts >= 3

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    await _retry_risk_client_binding(
        bind_risk_client=_bind_risk_client,
        retry_interval=2.5,
    )

    assert attempts == 3
    assert sleeps == [2.5, 2.5]
