from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor


def test_strategy_exit_atr_rules_request_daily_bar_subscription() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    targets = service._collect_rule_subscription_targets()

    assert targets == {("MNQ", "bar_1d"): {"mnq:strategy_exit"}}


@pytest.mark.asyncio
async def test_daily_atr_is_computed_from_bar_history_and_persisted() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_price({"symbol": "MNQ", "last": 24448.0})
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24400.0,
                }
            ]
        }
    )
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(15):
        close = previous_close + 8.0
        bars.append(
            {
                "timestamp": (start + timedelta(days=index)).isoformat(),
                "high": close + 6.0,
                "low": close - 4.0,
                "close": close,
            }
        )
        previous_close = close

    atr = await store.update_daily_atr_from_bars("MNQ", bars)

    assert atr == pytest.approx(14.0)
    price = await store.get_price("MNQ")
    position = await store.get_position("MNQ")
    assert price is not None and price.daily_atr == pytest.approx(14.0)
    assert position is not None and position.daily_atr == pytest.approx(14.0)

    await store.update_price({"symbol": "MNQ", "last": 24449.0})
    refreshed = await store.get_price("MNQ")

    assert refreshed is not None and refreshed.daily_atr == pytest.approx(14.0)


@pytest.mark.asyncio
async def test_bar_1d_payload_updates_daily_atr() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_price({"symbol": "MNQ", "last": 24500.0})
    monitor = RiskDataMonitor(
        RiskServiceSettings(),
        RiskService(RiskServiceSettings(), state_store=store),
        pubsub=None,  # type: ignore[arg-type]
        state_store=store,
    )
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars = []
    previous_close = 24000.0
    for index in range(15):
        close = previous_close + 8.0
        bars.append(
            {
                "timestamp": (start + timedelta(days=index)).isoformat(),
                "high": close + 6.0,
                "low": close - 4.0,
                "close": close,
            }
        )
        previous_close = close

    symbol = await monitor._update_daily_atr(
        {
            "symbol": "MNQ",
            "timeframe": "bar_1d",
            "interval": "1d",
            "bars": bars,
        }
    )

    assert symbol == "MNQ"
    price = await store.get_price("MNQ")
    assert price is not None and price.daily_atr == pytest.approx(14.0)
