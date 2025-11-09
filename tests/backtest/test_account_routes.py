from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src.backtest_service.accounts import AccountLedgerRegistry
from src.backtest_service.matching import MatchedFill
from src.backtest_service.models import BacktestCreateRequest
from tests.backtest.test_routes import _example_payload


pytest_plugins = ("tests.backtest.test_routes",)


@pytest.mark.anyio
async def test_account_routes_expose_snapshot_and_equity(app) -> None:
    service = app.state.backtest_service
    registry: AccountLedgerRegistry = app.state.account_registry
    account_publisher = app.state.account_publisher
    assert account_publisher is not None

    payload = BacktestCreateRequest(**_example_payload())
    run = await service.create_run(payload)
    run_id = run.run_id

    timestamps = iter(
        [
            datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 0, 0, 2, tzinfo=timezone.utc),
        ]
    )

    def clock() -> datetime:
        try:
            return next(timestamps)
        except StopIteration:  # pragma: no cover - defensive fallback
            return datetime.now(timezone.utc)

    await registry.create_ledger(
        run_id,
        account_publisher,
        initial_cash=100000.0,
        positions=None,
        clock=clock,
    )

    fill = MatchedFill(
        run_id=run_id,
        order_id=f"{run_id}-order",
        symbol="AAPL",
        side="BUY",
        quantity=5.0,
        price=110.0,
        fee=1.5,
        slippage=0.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    await registry.apply_fill(fill)
    await registry.mark_to_market(run_id, {"AAPL": 111.0})

    pubsub = app.state.redis_channel
    assert pubsub.messages  # type: ignore[attr-defined]
    assert any(
        channel.endswith(".account") and payload.get("run_id") == run_id
        for channel, payload in pubsub.messages  # type: ignore[attr-defined]
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        snapshot_response = await client.get(f"/api/backtests/{run_id}/account")
        equity_response = await client.get(f"/api/backtests/{run_id}/account/equity")
        positions_response = await client.get(f"/api/backtests/{run_id}/account/positions")

    assert snapshot_response.status_code == 200
    snapshot = snapshot_response.json()
    assert snapshot["run_id"] == run_id
    assert snapshot["positions"]
    assert snapshot["positions"][0]["symbol"] == "AAPL"
    assert pytest.approx(snapshot["positions"][0]["quantity"], rel=1e-6) == 5.0

    assert equity_response.status_code == 200
    equity = equity_response.json()
    assert equity["run_id"] == run_id
    assert equity["count"] >= 2
    assert equity["items"][0]["equity"] >= 0.0

    assert positions_response.status_code == 200
    positions = positions_response.json()
    assert positions["count"] == len(snapshot["positions"])
    assert positions["items"][0]["symbol"] == "AAPL"
