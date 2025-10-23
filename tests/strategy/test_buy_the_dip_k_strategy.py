from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from src.strategies.buy_the_dip_k import BuyTheDipKStrategy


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


def make_candle(ts: datetime, *, open_: float, high: float, low: float, close: float, volume: float) -> Dict[str, Any]:
    return {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "is_closed": True,
        "interval_end_ns": int(ts.timestamp() * 1_000_000_000),
    }


def test_buy_the_dip_k_triggers_order(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = BuyTheDipKStrategy()
    strategy.session_windows = ()
    strategy.cooldown_seconds = 0.0
    queue = FakeQueueManager()
    risk = FakeRiskManager(permitted=True)
    strategy.set_dependencies(queue_manager=queue, risk_manager=risk)

    timestamp = datetime(2024, 1, 2, 14, 45, tzinfo=timezone.utc)
    context = {
        "price": 100.0,
        "atr": 4.0,
        "rsi": 20.0,
        "vwap": 110.0,
        "volume": 3000.0,
        "volume_avg": 1500.0,
        "timestamp": timestamp,
        "cvd_divergence": True,
        "low": 98.5,
    }
    monkeypatch.setattr(strategy, "_build_signal_context", lambda: context)
    monkeypatch.setattr(strategy, "_now", lambda: 1_000_000.0)

    candle = {"interval_end_ns": int(timestamp.timestamp() * 1_000_000_000)}
    strategy.on_candle(candle)

    assert len(queue.tasks) == 1
    task = queue.tasks[0]
    assert task["type"] == "strategy_order"
    payload = task["payload"]
    assert payload["action"] == "BUY"
    assert payload["type"] == "LIMIT"
    assert payload["qty"] == strategy.default_quantity
    assert payload["price"] >= context["price"]
    meta = payload["meta"]
    assert meta["stop_loss"] == pytest.approx(payload["price"] - strategy.stop_loss_points)
    assert meta["take_profit"] == pytest.approx(payload["price"] + strategy.take_profit_points)
    assert meta["cvd_divergence"] is True


def test_buy_the_dip_k_respects_cooldown_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = BuyTheDipKStrategy()
    strategy.session_windows = ()
    strategy.cooldown_seconds = 60.0
    strategy.max_trades_per_session = 1
    queue = FakeQueueManager()
    risk = FakeRiskManager(permitted=True)
    strategy.set_dependencies(queue_manager=queue, risk_manager=risk)

    timestamp = datetime(2024, 1, 2, 14, 45, tzinfo=timezone.utc)
    context = {
        "price": 100.0,
        "atr": 4.0,
        "rsi": 20.0,
        "vwap": 110.0,
        "volume": 3000.0,
        "volume_avg": 1500.0,
        "timestamp": timestamp,
        "cvd_divergence": True,
        "low": 98.0,
    }
    monkeypatch.setattr(strategy, "_build_signal_context", lambda: context)
    now_holder = {"value": 1_000_000.0}
    monkeypatch.setattr(strategy, "_now", lambda: now_holder["value"])

    candle = {"interval_end_ns": int(timestamp.timestamp() * 1_000_000_000)}
    strategy.on_candle(candle)
    assert len(queue.tasks) == 1

    # Cooldown prevents immediate second signal
    strategy.on_candle(candle)
    assert len(queue.tasks) == 1

    # Advance time past cooldown but exceed daily limit
    now_holder["value"] += 3600.0
    strategy.on_candle(candle)
    assert len(queue.tasks) == 1


def test_buy_the_dip_k_builds_context_from_candles(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = BuyTheDipKStrategy()
    strategy.session_windows = ()
    base_time = datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc)
    candles = []
    price = 110.0
    for index in range(59):
        open_ = price
        close = price - 0.5
        high = max(open_, close) + 0.25
        low = min(open_, close) - 0.25
        candles.append(
            make_candle(
                base_time + timedelta(minutes=index + 1),
                open_=open_,
                high=high,
                low=low,
                close=close,
                volume=1000.0,
            )
        )
        price = close
    # Final candle: gap lower open, close above open to create CVD divergence
    final_open = price - 1.5
    final_close = final_open + 1.0  # still below previous close
    candles.append(
        make_candle(
            base_time + timedelta(minutes=60),
            open_=final_open,
            high=final_close + 0.25,
            low=final_open - 0.25,
            close=final_close,
            volume=2000.0,
        )
    )
    with strategy._candles_lock:  # type: ignore[attr-defined]
        strategy._candles.clear()  # type: ignore[attr-defined]
        for candle in candles:
            strategy._candles.append(candle)  # type: ignore[attr-defined]

    context = strategy._build_signal_context()
    assert context is not None
    assert context["price"] == pytest.approx(final_close)
    assert context["volume"] == pytest.approx(2000.0)
    assert context["volume_avg"] > 0
    assert context["atr"] > 0
    assert context["cvd_divergence"] is True
