import inspect
import logging
from datetime import datetime, timezone
from typing import Any

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager
from src.server.account import AccountPosition, AccountPositionsResponse
from src.strategy.orders_client import StrategyOrderExecutor
from src.strategy.resources import StrategyServiceResources


class _StubAccountClient:
    def __init__(self, response: AccountPositionsResponse) -> None:
        self._response = response
        self.calls = 0

    async def fetch_positions(self) -> AccountPositionsResponse:
        self.calls += 1
        return self._response


class _NeverSubmittingClient:
    def __init__(self) -> None:
        self.submissions: list[Any] = []

    async def submit_order(self, submission: Any) -> dict[str, Any]:
        self.submissions.append(submission)
        raise AssertionError("Order submission should not occur when risk blocks the order")


class _StrategyStub:
    def __init__(self, identifier: Any, name: str) -> None:
        self.identifier = identifier
        self.name = name
        self.description = name
        self.logger = logging.getLogger(f"strategy.{name}")
        self.runtime_telemetry = None
        self.runtime_config = None


def _build_positions_response(
    position_value: float,
    *,
    unrealized: float | None = None,
    loss_duration: float | None = None,
) -> AccountPositionsResponse:
    position = AccountPosition(
        account="TEST",
        contract_id=1,
        symbol="AAPL",
        sec_type="STK",
        exchange="NASDAQ",
        currency="USD",
        position=position_value,
        avg_cost=150.0,
        unrealized_pnl=unrealized,
        loss_duration=loss_duration,
    )
    return AccountPositionsResponse(
        account="TEST",
        currency="USD",
        updated_at=datetime.now(timezone.utc),
        positions=[position],
        count=1,
    )


@pytest.mark.asyncio
async def test_position_provider_supports_async_and_cache_behavior() -> None:
    response = _build_positions_response(2.0)
    account_client = _StubAccountClient(response)
    resources = StrategyServiceResources(account_client=account_client)

    provider = resources._create_position_provider()
    assert provider is not None

    first_result = provider("strategy-1", "AAPL")
    assert inspect.isawaitable(first_result)
    value = await first_result
    assert value == pytest.approx(2.0)
    assert account_client.calls == 1
    entry = resources._position_cache.get("AAPL")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(2.0)
    alias_entry = resources._position_cache.get("strategy-1:AAPL")
    assert alias_entry is entry

    second_result = provider("strategy-1", "AAPL")
    assert not inspect.isawaitable(second_result)
    assert second_result == pytest.approx(2.0)
    assert account_client.calls == 1

    fallback_result = provider("AAPL")
    assert fallback_result == pytest.approx(2.0)
    assert account_client.calls == 1


@pytest.mark.asyncio
async def test_risk_logging_includes_non_zero_position_from_provider(caplog: pytest.LogCaptureFixture) -> None:
    response = _build_positions_response(3.5)
    account_client = _StubAccountClient(response)
    resources = StrategyServiceResources(account_client=account_client)
    provider = resources._create_position_provider()
    assert provider is not None

    resources.ingest_account_snapshot(
        {
            "metrics": {
                "positions": {
                    "AAPL": {"quantity": 3.5},
                }
            }
        }
    )

    risk_manager = StrategyRiskManager()
    risk_manager.register_strategy(StrategyRiskConfig(strategy_id=7, max_position=1.0))

    orders_client = _NeverSubmittingClient()
    executor = StrategyOrderExecutor(
        orders_client,
        risk_manager=risk_manager,
        position_provider=provider,
        position_snapshot_lookup=resources.snapshot_position,
    )

    strategy = _StrategyStub(identifier=7, name="risk-test")
    caplog.set_level(logging.INFO, logger=strategy.logger.name)

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 1}
    await executor.handle_orders(strategy, [order])

    assert account_client.calls == 0
    assert not orders_client.submissions
    entry = resources._position_cache.get("AAPL")
    assert entry is not None
    assert getattr(entry, "position") == pytest.approx(3.5)

    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "strategy.risk.evaluated"
    ]
    assert records, "expected risk evaluation log entry"
    payload = records[-1].payload
    assert payload["position"] == pytest.approx(3.5)
    assert payload["position_source"] == "account_snapshot"
    assert payload["risk_status"] == "blocked"
    assert payload["reason"]
