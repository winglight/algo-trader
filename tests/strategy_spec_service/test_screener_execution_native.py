from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.screener_strategy import ScreenerStrategyContract
from src.strategy_spec_service.screener_execution_native import NativeScreenerExecution
from src.strategy_spec_service.screener_execution_protection import build, active_records
from src.strategy_spec_service.screener_bindings import router
from tests.copilot_service.test_screener_contract import dedicated


def native():
    spec = SimpleNamespace(
        _orders_client=SimpleNamespace(
            list_orders=AsyncMock(return_value=SimpleNamespace(items=[])),
            submit_order_intent=AsyncMock(
                return_value=SimpleNamespace(
                    order=SimpleNamespace(
                        model_dump=lambda **kwargs: {"id": 10, "status": "Submitted"}
                    )
                )
            ),
        ),
        _risk_client=SimpleNamespace(
            register_spec_runtime=AsyncMock(),
            evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)),
        ),
    )
    broker = SimpleNamespace(get_account_pnl=AsyncMock(return_value={"dailyPnL": 0}))
    return NativeScreenerExecution(
        spec, None, broker, fee_profile_id="fee_profile.ibkr_default.v2", calendar=None
    )


def test_arming_api_keeps_native_admin_boundary_and_rejects_execution_connection_overrides():
    app = FastAPI()
    app.include_router(router)
    execution = SimpleNamespace(
        require_available=lambda: None, native=SimpleNamespace(definition=AsyncMock())
    )
    app.state.strategy_spec_repository = SimpleNamespace(get_version=AsyncMock())
    app.state.screener_execution = execution
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(roles=())
    client = TestClient(app)
    body = {"screenerId": "s", "packageId": 1, "versionId": 1}
    assert client.post("/spec/screener-bindings", json=body).status_code == 403
    assert (
        client.patch(
            "/spec/screener-bindings/b", json={"enabled": False, "expectedRevision": 1}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/spec/screener-bindings",
            json={**body, "broker": "override", "account": "override", "environment": "LIVE"},
        ).status_code
        == 422
    )
    execution.native.definition.assert_not_awaited()
    app.state.strategy_spec_repository.get_version.assert_not_awaited()


def test_symbols_share_metrics_owner_but_keep_distinct_native_protection_identities():
    binding = dict(binding_id="bound", package_id=1, version_id=2)
    contract = ScreenerStrategyContract.model_validate(dedicated())
    a, b = [build(binding, contract, symbol) for symbol in ("AAA", "BBB")]
    assert a["workflowId"] != b["workflowId"] and a["specHash"] != b["specHash"]
    assert (
        a["metadata"]["metricsOwnerId"]
        == b["metadata"]["metricsOwnerId"]
        == "screener-binding:bound"
    )
    assert "account" not in json.dumps(a)


@pytest.mark.asyncio
async def test_owned_native_protection_survives_pause_and_excludes_foreign_lots():
    binding = dict(binding_id="bound", package_id=1, version_id=2)
    record = build(binding, ScreenerStrategyContract.model_validate(dedicated()), "AAA")
    svc = SimpleNamespace(
        repository=SimpleNamespace(
            fetch_all=AsyncMock(return_value=[{"protection_json": json.dumps(record)}])
        ),
        _orders_client=SimpleNamespace(
            get_current_strategy_positions=AsyncMock(
                return_value={
                    "schemaVersion": "strategy-positions.v1",
                    "positions": [{"ownerId": "foreign", "issues": []}],
                }
            )
        ),
    )
    assert await active_records(svc, "AAA") == []
    svc._orders_client.get_current_strategy_positions.return_value["positions"].append(
        {"ownerId": "screener-binding:bound", "issues": []}
    )
    assert await active_records(svc, "AAA") == [record]
    assert "enabled" not in svc.repository.fetch_all.call_args.args[0]


@pytest.mark.asyncio
async def test_close_uses_only_surviving_binding_lots_and_explicit_close_semantics():
    port = native()
    own = dict(
        positionId="lot",
        deploymentId=None,
        openedAt="2026-11-17T15:00:00Z",
        ownerId="screener-binding:bound",
        workflowId="w",
        specHash="h",
        strategyName="ORB",
        contractId=11,
        localSymbol="AAA",
        quantity="2",
        side="LONG",
        entryLinks=[{"order_id": "1", "quantity": "2"}],
        issues=[],
    )
    port.spec._orders_client.get_current_strategy_positions = AsyncMock(
        return_value={
            "schemaVersion": "strategy-positions.v1",
            "positions": [{**own, "ownerId": "foreign"}, own],
        }
    )
    await port.close_symbol(
        {"binding_id": "bound", "package_id": 1, "version_id": 2},
        "AAA",
        "SESSION_FLATTEN",
        "2026-11-17T20:55:00Z",
    )
    order = port.spec._orders_client.submit_order_intent.call_args.args[0]
    assert order["quantity"] == 2 and order["side"] == "sell" and order["reduceOnly"]
    assert (
        order["metadata"]["positionEffect"] == "CLOSE"
        and order["metadata"]["performanceEntryLinks"] == own["entryLinks"]
    )
    port.spec._orders_client.submit_order_intent.assert_awaited_once()


@pytest.mark.asyncio
async def test_cost_and_account_loss_checks_use_native_values_without_free_or_zero_pnl_fallback():
    port = native()
    estimate = port.cost("AAA", 100, 99)
    assert estimate(1) > 0
    port.broker.get_account_pnl.return_value = None
    intent = {"metadata": {"entrySignal": {}, "screenerRiskPolicy": {"accountDailyLoss": "200"}}}
    with pytest.raises(ValueError, match="DAILY_PNL_UNAVAILABLE"):
        await port.submit(intent, {})
    port.spec._orders_client.submit_order_intent.assert_not_awaited()
    port.broker.get_account_pnl.return_value = {"dailyPnL": -201}
    assert (await port.submit(intent, {}))["reason"] == "ACCOUNT_DAILY_LOSS_STOP"


@pytest.mark.asyncio
async def test_capital_requires_fresh_matching_executable_ask_not_a_last_trade_or_close():
    port = native()
    now = datetime(2026, 11, 17, 15, tzinfo=UTC)
    quote = SimpleNamespace(symbol="AAA", status="ok", timestamp=now, ask=101, last=99, close=98)
    market = SimpleNamespace(fetch_latest_ticker=AsyncMock(return_value=quote))
    port.spec._ensure_market_data_client = AsyncMock(return_value=market)
    port.broker.get_account_summary = AsyncMock(
        return_value=[SimpleNamespace(tag="AvailableFunds", currency="USD", value="10000")]
    )
    assert await port.capital("AAA", now=now) == (101, 10000, 0)
    for stamp in (now - timedelta(seconds=11), now + timedelta(seconds=1)):
        quote.timestamp = stamp
        with pytest.raises(ValueError, match="QUOTE_STALE"):
            await port.capital("AAA", now=now)
    quote.timestamp = now
    quote.ask = None
    with pytest.raises(ValueError, match="QUOTE_MISSING"):
        await port.capital("AAA", now=now)
    quote.ask = 101
    quote.symbol = "FOREIGN"
    with pytest.raises(ValueError, match="QUOTE_MISSING"):
        await port.capital("AAA", now=now)


@pytest.mark.asyncio
async def test_history_requires_real_explicit_closed_intervals_and_no_gaps():
    port = native()
    opened = datetime(2026, 11, 17, 14, 30, tzinfo=UTC)
    prior_close = opened - timedelta(hours=17, minutes=30)
    port.calendar = SimpleNamespace(
        session=AsyncMock(return_value=SimpleNamespace(closed=False, session_close=prior_close))
    )
    source = []
    for begin, count in [(prior_close - timedelta(minutes=75), 15), (opened, 4)]:
        for i in range(count):
            start = begin + timedelta(minutes=i * 5)
            source.append(
                SimpleNamespace(
                    start=start,
                    end=start + timedelta(minutes=5),
                    timestamp=start,
                    is_closed=True,
                    open=100,
                    high=101,
                    low=99,
                    close=100,
                    volume=10,
                )
            )
    packet = SimpleNamespace(symbol="AAA", timeframe="5m", count=len(source), items=source)
    market = SimpleNamespace(fetch_historical=AsyncMock(return_value=packet))
    port.spec._ensure_market_data_client = AsyncMock(return_value=market)
    day = SimpleNamespace(session_open=opened, session_date=opened.date())
    rows = await port.history("AAA", day, opened + timedelta(minutes=20))
    assert len(rows) == 19 and all(row["is_closed"] for row in rows)
    packet.items = source[:-1]
    packet.count = len(packet.items)
    with pytest.raises(ValueError, match="HISTORY_GAP"):
        await port.history("AAA", day, opened + timedelta(minutes=20))
