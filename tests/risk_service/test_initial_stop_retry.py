"""Initial stop handoff retries stay bounded while Orders is unavailable."""
import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.strategy_orders_api import (
    AsyncOrdersClient,
    OrdersClientResponseError,
    OrdersClientUnavailable,
)
from src.risk_service import position_protection
from src.risk_service.live_position_orders import LivePositionOrders
from src.risk_service.position_protection import PositionProtection


def setup_protection(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        position_protection, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    protection = PositionProtection(SimpleNamespace())
    context = PositionRiskContext(
        symbol="FIXTURE", account="fixture-account", contract_id=1, quantity=1, avg_cost=100
    )
    return protection, context, clock


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http_503", "not_ready", "transport"])
async def test_initial_stop_retries_after_orders_recovers(monkeypatch, failure):
    protection, context, clock = setup_protection(monkeypatch)
    recovered = False
    requests = []
    projections = []

    async def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/healthz":
            if failure == "not_ready" and not recovered:
                return httpx.Response(503, json={"status": "unavailable"})
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/orders/strategy-positions"
        if not recovered:
            if failure == "transport":
                raise httpx.ConnectError("synthetic connection loss", request=request)
            return httpx.Response(
                503, json={"detail": "strategy_position_flat_boundary_unavailable"}
            )
        return httpx.Response(
            200, json={"schemaVersion": "strategy-positions.v1", "positions": []}
        )

    client = AsyncOrdersClient(
        "http://orders.invalid",
        transport=httpx.MockTransport(respond),
        max_retries=0,
        readiness_timeout=0.1,
        readiness_max_wait=0.1,
        readiness_cache_ttl=0,
    )

    async def prepare(current):
        projections.append(await client.strategy_positions(current.symbol))

    prepare_mock = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare_mock)
    try:
        await protection._refresh_initial_stop(context)
        assert prepare_mock.await_count == 1
        assert projections == []
        first_attempt_requests = list(requests)

        # Recovery before the cooldown ends must not trigger per-snapshot reads.
        recovered = True
        for clock.now in (101.0, 105.0, 109.999):
            await protection._refresh_initial_stop(context)
        assert requests == first_attempt_requests
        assert prepare_mock.await_count == 1

        clock.now = 110.0
        await protection._refresh_initial_stop(context)
        assert prepare_mock.await_count == 2
        assert projections == [
            {"schemaVersion": "strategy-positions.v1", "positions": []}
        ]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OrdersClientResponseError(503, "strategy_position_flat_boundary_unavailable"),
        OrdersClientUnavailable("Orders service is not ready"),
    ],
    ids=["http_503", "not_ready"],
)
async def test_continuing_outage_renews_the_initial_stop_cooldown(monkeypatch, error):
    protection, context, clock = setup_protection(monkeypatch)
    prepare = AsyncMock(side_effect=[error, error, None])
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)

    await protection._refresh_initial_stop(context)
    clock.now = 110.0
    await protection._refresh_initial_stop(context)
    assert prepare.await_count == 2
    clock.now = 119.999
    await protection._refresh_initial_stop(context)
    assert prepare.await_count == 2
    clock.now = 120.0
    await protection._refresh_initial_stop(context)
    assert prepare.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OrdersClientResponseError(422, "invalid request"),
        OrdersClientResponseError(500, "unexpected server error"),
        OrdersClientResponseError(504, "gateway timeout"),
        ValueError("invalid projection"),
    ],
    ids=["http_422", "http_500", "http_504", "invalid_projection"],
)
async def test_other_initial_stop_errors_still_propagate(monkeypatch, error):
    protection, context, _ = setup_protection(monkeypatch)
    prepare = AsyncMock(side_effect=[error, None])
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)

    with pytest.raises(type(error)) as raised:
        await protection._refresh_initial_stop(context)
    assert raised.value is error
    assert protection._initial_stop_retry_at == {}
    await protection._refresh_initial_stop(context)
    assert prepare.await_count == 2


@pytest.mark.asyncio
async def test_initial_stop_cancellation_still_propagates(monkeypatch):
    protection, context, _ = setup_protection(monkeypatch)
    prepare = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)

    with pytest.raises(asyncio.CancelledError):
        await protection._refresh_initial_stop(context)
    assert protection._initial_stop_retry_at == {}


@pytest.mark.asyncio
async def test_handoff_worker_does_not_repeat_unavailable_orders_work(monkeypatch, caplog):
    protection, context, clock = setup_protection(monkeypatch)
    prepare = AsyncMock(side_effect=OrdersClientUnavailable("Orders service is not ready"))
    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)
    handoffs = LivePositionOrders()
    key = ("initial_stop", context.account, context.contract_id)

    for clock.now in (100.0, 101.0, 109.0):
        handoffs.enqueue(key, partial(protection._refresh_initial_stop, context))
        await handoffs.stop()

    assert prepare.await_count == 1
    assert not [
        record for record in caplog.records
        if "Live position order handoff failed" in record.getMessage()
    ]
    assert sum(
        "Initial stop awaits Orders evidence" in record.getMessage()
        for record in caplog.records
    ) == 1


@pytest.mark.asyncio
async def test_initial_handoff_waits_for_live_position_projection_to_converge(monkeypatch, caplog):
    from src.risk_service.strategy_positions import contexts

    protection, context, clock = setup_protection(monkeypatch)
    projection = {"schemaVersion": "strategy-positions.v1", "positions": []}
    protection.service._orders_client = SimpleNamespace(strategy_positions=AsyncMock(return_value=projection))
    protection.service._exit_position_epsilon = 1e-9
    protection.service._spec_runtime_registry = SimpleNamespace(resolve_by_strategy_identity=lambda **_: None)
    protection.service._parse_datetime_value = lambda value: value
    prepared = []

    async def prepare(current):
        prepared.extend(await contexts(protection.service, current))

    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)
    handoffs = LivePositionOrders()
    key = ("initial_stop", context.account, context.contract_id)
    for clock.now in (100.0, 101.0):
        handoffs.enqueue(key, partial(protection._refresh_initial_stop, context))
        await handoffs.stop()

    assert not prepared
    assert protection.service._orders_client.strategy_positions.await_count == 2
    assert not protection._initial_stop_retry_at
    assert not any("Live position order handoff failed" in rec.getMessage() for rec in caplog.records)
    assert sum("strategy_position_projection_not_converged" in rec.getMessage() for rec in caplog.records) == 1

    projection["positions"] = [{
        "symbol": context.symbol, "account": context.account, "contractId": context.contract_id,
        "quantity": 1, "side": "LONG", "ownerId": "MANUAL", "strategyName": "Manual",
        "positionId": "synthetic-cycle", "avgCost": 100, "openedAt": "2026-12-08T00:00:00Z", "entryLinks": [],
    }]
    clock.now = 102.0
    handoffs.enqueue(key, partial(protection._refresh_initial_stop, context))
    await handoffs.stop()

    assert protection.service._orders_client.strategy_positions.await_count == 3
    assert [current.position_lifecycle_id for current in prepared] == ["synthetic-cycle"]
    assert not protection._initial_stop_projection_log_at


@pytest.mark.asyncio
async def test_initial_handoff_does_not_treat_non_finite_quantities_as_pending(monkeypatch):
    from src.risk_service.strategy_positions import contexts, PositionProjectionPending

    protection, context, _ = setup_protection(monkeypatch)
    projection = {"schemaVersion": "strategy-positions.v1", "positions": [{
        "symbol": context.symbol, "account": context.account, "contractId": context.contract_id,
        "quantity": float("nan"), "side": "LONG",
    }]}
    protection.service._orders_client = SimpleNamespace(strategy_positions=AsyncMock(return_value=projection))
    protection.service._exit_position_epsilon = 1e-9

    async def prepare(current):
        await contexts(protection.service, current)

    monkeypatch.setattr(protection, "_prepare_initial_stops", prepare)
    with pytest.raises(ValueError, match="strategy_position_projection_not_converged") as raised:
        await protection._refresh_initial_stop(context)
    assert not isinstance(raised.value, PositionProjectionPending)
    assert protection._initial_stop_retry_at == {}
