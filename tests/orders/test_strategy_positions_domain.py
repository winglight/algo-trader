"""Ordinary strategy lots must not consume native option positions (BUG-880)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.daily_metrics_cache import BindingVersion, DailyMetricsCache
from src.orders.performance_service import CurrentPerformanceAccountScope, PerformanceService
from src.orders.routes.orders import router


def stock_ledger(sec_type="STK"):
    row = dict(adapter_execution_id="stock-fill", order_id="1634", side="SELL", quantity=40,
               price=655.45, commission=1.54, metrics_owner_id="spec-deployment:43",
               adapter_id="ib", account="DU1", symbol="QQQ", sec_type=sec_type,
               contract_fingerprint="conid:320227571", currency="USD", commission_currency="USD",
               price_multiplier=1, position_effect="OPEN", fill_time="2026-11-17T15:35:20Z")
    ledger = PerformanceLedger([row])
    ledger.account_scope = {"accountId": "DU1", "adapterId": "ib"}
    return ledger


def position(sec_type="STK", contract_id=320227571, quantity=-40, **extra):
    return SimpleNamespace(symbol="QQQ", account="DU1", sec_type=sec_type,
                           contract_id=contract_id, position=quantity, local_symbol="QQQ", **extra)


async def read_positions(monkeypatch, ledger, positions):
    monkeypatch.setattr(PerformanceService, "current_account_ledger", AsyncMock(return_value=ledger))
    broker = SimpleNamespace(get_positions=AsyncMock(return_value=positions))
    app = FastAPI()
    app.state.order_repository = SimpleNamespace()
    app.state.order_service = SimpleNamespace(_ensure_ib_client=AsyncMock(return_value=broker))
    app.include_router(router)
    async with httpx.AsyncClient(base_url="http://orders", transport=httpx.ASGITransport(app=app)) as client:
        return await client.get("/orders/strategy-positions", params={"symbol": "QQQ"})


@pytest.mark.asyncio
@pytest.mark.parametrize("sec_type", ["OPT", "FOP", "BAG", "OPTION", "OPTIONS", "US_OPTION", " opt "])
@pytest.mark.parametrize("option_first", [True, False])
async def test_mixed_underlying_positions_preserve_stock_lots(monkeypatch, sec_type, option_first):
    ledger = stock_ledger()
    options = [position(sec_type, 942271691, 1), position(sec_type, 941723002, -1)]
    positions = [*options, position()] if option_first else [position(), *options]
    response = await read_positions(monkeypatch, ledger, positions)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ledgerRevision"] == ledger.revision
    assert [(p["ownerId"], p["side"], p["quantity"], p["instrumentId"]) for p in payload["positions"]] == [
        ("spec-deployment:43", "SHORT", "40", "conid:320227571"),
    ]


@pytest.mark.asyncio
async def test_option_only_book_has_no_ordinary_strategy_lots(monkeypatch):
    response = await read_positions(monkeypatch, stock_ledger(), [position("OPT", 942271691, 1)])
    assert response.status_code == 200, response.text
    assert response.json()["positions"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sec_type", ["STK", "FUT", "UNKNOWN", ""])
async def test_unmatched_ordinary_or_unclassified_position_remains_unavailable(monkeypatch, sec_type):
    response = await read_positions(monkeypatch, stock_ledger(), [
        position("OPT", 942271691, 1), position(sec_type, 999, -40),
    ])
    assert response.status_code == 503
    assert response.json() == {"detail": "strategy_position_flat_boundary_unavailable"}


@pytest.mark.asyncio
async def test_future_lots_are_still_projected(monkeypatch):
    response = await read_positions(monkeypatch, stock_ledger("FUT"), [position("FUT")])
    assert response.status_code == 200, response.text
    assert response.json()["positions"][0]["quantity"] == "40"


@pytest.mark.asyncio
async def test_other_accounts_and_symbols_do_not_require_a_boundary(monkeypatch):
    other_account = position(contract_id=999)
    other_account.account = "OTHER"
    other_symbol = position(contract_id=998)
    other_symbol.symbol = "SPY"
    response = await read_positions(monkeypatch, stock_ledger(), [other_account, other_symbol, position()])
    assert response.status_code == 200, response.text
    assert len(response.json()["positions"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("late_fill", [True, False])
async def test_missing_boundary_refreshes_committed_evidence_once_through_orders(monkeypatch, caplog, late_fill):
    old_ledger = stock_ledger()
    opening, = old_ledger._source_rows
    current_ledger = PerformanceLedger([opening, {**opening, "adapter_execution_id": "late-fill", "quantity": 10}])
    current_ledger.account_scope = old_ledger.account_scope
    scope = CurrentPerformanceAccountScope("ib", "paper", "logical", "DU1", 1)
    repository = SimpleNamespace(performance_account_scope_provider=AsyncMock(return_value=scope))
    binding = AsyncMock(return_value=BindingVersion.from_scope(scope))
    cache = repository.daily_metrics_cache = DailyMetricsCache(repository, binding)
    build_ledger = AsyncMock(side_effect=[old_ledger, current_ledger if late_fill else old_ledger])
    monkeypatch.setattr(PerformanceService, "ledger", build_ledger)
    refresh = AsyncMock(wraps=cache.refresh)
    monkeypatch.setattr(cache, "refresh", refresh)
    previous_projection = Mock(wraps=old_ledger.active_strategy_positions)
    monkeypatch.setattr(old_ledger, "active_strategy_positions", previous_projection)
    broker = SimpleNamespace(get_positions=AsyncMock(return_value=[position(quantity=-50)]))
    app = FastAPI()
    app.state.order_repository = repository
    app.state.order_service = SimpleNamespace(_ensure_ib_client=AsyncMock(return_value=broker))
    app.include_router(router)

    async def wait_for_refresh(count):
        async with asyncio.timeout(2):
            while refresh.await_count < count or cache._lock.locked():
                await asyncio.sleep(0)

    worker = asyncio.create_task(cache.run())
    try:
        await wait_for_refresh(1)
        ledger = cache._snapshot[5]
        # Repeated reads over the same immutable facts preserve the error
        # without replaying the same failed projection on the request path.
        for _ in range(3):
            with pytest.raises(ValueError, match="strategy_position_flat_boundary_unavailable"):
                ledger.active_strategy_positions(account="DU1", instrument="conid:320227571", quantity=-50)
        assert previous_projection.call_count == 1

        async with httpx.AsyncClient(base_url="http://orders", transport=httpx.ASGITransport(app=app)) as client:
            first = await client.get("/orders/strategy-positions", params={"symbol": "QQQ"})
            assert first.status_code == 503
            assert first.json() == {"detail": "strategy_position_flat_boundary_unavailable"}
            await wait_for_refresh(2)
            for _ in range(3):
                response = await client.get("/orders/strategy-positions", params={"symbol": "QQQ"})
                if late_fill:
                    assert response.status_code == 200
                    [owned] = response.json()["positions"]
                    assert (owned["ownerId"], owned["side"], owned["quantity"]) == ("spec-deployment:43", "SHORT", "50")
                else:
                    assert response.status_code == 503
        assert build_ledger.await_count == 2
        [record] = [record for record in caplog.records if getattr(record, "event", None) ==
                    "strategy_position.flat_boundary_missing"]
        assert (record.instrument, record.broker_quantity, record.ledger_revision) == (
            "conid:320227571", "-50", old_ledger.revision,
        )
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
