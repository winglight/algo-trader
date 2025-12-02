from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

import asyncio

import pytest

from src.strategies.buy_the_dip import BuyTheDipStrategy


@dataclass
class FakeQueueManager:
    tasks: List[Dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.tasks is None:
            self.tasks = []

    def add_task(self, task_type: str, payload: Dict[str, Any]) -> str:
        self.tasks.append({"type": task_type, "payload": payload})
        return f"task-{len(self.tasks)}"


class FakeRiskManager:
    def __init__(self, permitted: bool = True, reason: str = "") -> None:
        self.permitted = permitted
        self.reason = reason
        self.calls: int = 0

    def check_circuit_breaker_before_new_order(self) -> tuple[bool, str]:
        self.calls += 1
        return self.permitted, self.reason


def make_candles(close: float, length: int = 60) -> list[dict[str, Any]]:
    base = []
    value = 100.0
    for _ in range(length - 1):
        value += 0.2
        base.append(
            {
                "open": value - 0.1,
                "close": value,
                "high": value + 0.2,
                "low": value - 0.3,
                "volume": 1000.0,
                "is_closed": True,
            }
        )
    base.append(
        {
            "open": close + 1.0,
            "close": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "volume": 1500.0,
            "is_closed": True,
        }
    )
    return base


def test_buy_the_dip_triggers_order_when_conditions_met() -> None:
    strategy = BuyTheDipStrategy()
    strategy.cooldown_seconds = 0.0
    strategy.dip_threshold = 0.001
    strategy.rsi_oversold = 80.0
    strategy.cvd_z_entry = -1.0
    candles = make_candles(98.0)
    with strategy._candles_lock:  # type: ignore[attr-defined]
        strategy._candles.clear()  # type: ignore[attr-defined]
        for candle in candles:
            strategy._candles.append(candle)  # type: ignore[attr-defined]
    queue = FakeQueueManager()
    strategy.set_dependencies(queue_manager=queue)
    latest = candles[-1]
    strategy.on_candle(latest)
    orders = asyncio.run(strategy.generate_orders())

    assert len(orders) == 1
    payload = orders[0]
    assert payload["side"] == "BUY"
    assert payload["quantity"] == pytest.approx(float(strategy.default_quantity))
    meta = payload["metadata"]
    assert meta["stop_loss"] < meta["entry_price"]
    assert meta["take_profit"] > meta["entry_price"]


def test_buy_the_dip_respects_cooldown_and_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = BuyTheDipStrategy()
    strategy.cooldown_seconds = 30.0
    strategy.signal_frequency_seconds = 0.0
    strategy.dip_threshold = 0.0
    strategy.rsi_oversold = 100.0
    strategy.cvd_z_entry = -5.0
    candles = make_candles(90.0)
    with strategy._candles_lock:  # type: ignore[attr-defined]
        strategy._candles.clear()  # type: ignore[attr-defined]
        for candle in candles:
            strategy._candles.append(candle)  # type: ignore[attr-defined]
    queue = FakeQueueManager()
    risk = FakeRiskManager(permitted=False, reason="breaker")
    strategy.set_dependencies(queue_manager=queue, risk_manager=risk)
    clock: Dict[str, float] = {"monotonic": 0.0, "wall": 0.0}

    def monotonic_now() -> float:
        return clock["monotonic"]

    def wall_clock_now() -> float:
        return clock["wall"]

    def advance(monotonic: float = 0.0, wall: float = 0.0) -> None:
        clock["monotonic"] += monotonic
        clock["wall"] += wall

    monkeypatch.setattr(strategy, "_monotonic_now", monotonic_now)
    monkeypatch.setattr(strategy, "_wall_clock_now", wall_clock_now)

    strategy.on_candle(candles[-1])
    assert asyncio.run(strategy.generate_orders()) == []
    assert risk.calls == 1

    risk.permitted = True
    strategy.on_candle(candles[-1])
    first_orders = asyncio.run(strategy.generate_orders())
    assert len(first_orders) == 1

    # Cooldown should block immediate second signal
    strategy.on_candle(candles[-1])
    assert asyncio.run(strategy.generate_orders()) == []

    advance(monotonic=35.0, wall=35.0)
    strategy.on_candle(candles[-1])
    follow_up_orders = asyncio.run(strategy.generate_orders())
    assert len(follow_up_orders) == 1


def test_apply_parameter_updates_resubscribes(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = BuyTheDipStrategy()
    monkeypatch.setattr(strategy, "_use_unified_data", True)
    strategy.active = True
    called: Dict[str, int] = {"teardown": 0, "ensure": 0}

    def teardown() -> None:
        called["teardown"] += 1

    def ensure() -> None:
        called["ensure"] += 1

    monkeypatch.setattr(strategy, "_teardown_unified_subscription", teardown)
    monkeypatch.setattr(strategy, "_ensure_unified_subscription", ensure)

    applied = strategy.apply_parameter_updates({"symbol": "mnq"})

    assert applied["symbol"] == "mnq"
    assert strategy.symbol == "MNQ"
    assert called == {"teardown": 1, "ensure": 1}


def test_on_market_event_ingests_closed_bar_and_queues_order() -> None:
    strategy = BuyTheDipStrategy()
    strategy.cooldown_seconds = 0.0
    strategy.signal_frequency_seconds = 0.0
    strategy.dip_threshold = 0.0
    strategy.rsi_oversold = 100.0
    strategy.cvd_z_entry = -10.0
    strategy.ma_fast_period = 2
    strategy.ma_slow_period = 3
    strategy.cvd_window = 5
    strategy.trend_tolerance = 1.0

    candles = make_candles(80.0, length=12)
    with strategy._candles_lock:  # type: ignore[attr-defined]
        strategy._candles.clear()  # type: ignore[attr-defined]
        for candle in candles[:-1]:
            strategy._candles.append(candle)  # type: ignore[attr-defined]

    event = {
        "symbol": strategy.symbol,
        "bar": {
            **candles[-1],
            "interval": strategy.interval,
            "is_closed": True,
            "timestamp": 1_700_000_000,
        },
        "interval": strategy.interval,
        "is_closed": True,
        "timestamp": 1_700_000_000,
    }

    asyncio.run(strategy.on_market_event(event))

    with strategy._pending_orders_lock:  # type: ignore[attr-defined]
        assert len(strategy._pending_orders) == 1  # type: ignore[attr-defined]

    orders = asyncio.run(strategy.generate_orders())

    assert len(orders) == 1
    assert orders[0]["side"] == "BUY"
