from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import time

import pytest

from src.dom import DomCacheManager, DomDepthUpdate, DomLevel, DomSignalTracker


@pytest.fixture
def cache_manager(tmp_path) -> DomCacheManager:
    return DomCacheManager(base_dir=tmp_path, flush_interval=3600, retention_days=3650)


def _create_depth_update(symbol: str, *, metrics: dict[str, float | int | str | None]) -> DomDepthUpdate:
    received_at = datetime.fromtimestamp(metrics.get("timestamp", 0.0) / 1000.0, tz=timezone.utc)
    bids = (DomLevel(price=Decimal("100"), size=Decimal("1")),)
    asks = (DomLevel(price=Decimal("101"), size=Decimal("1")),)
    return DomDepthUpdate(symbol=symbol, bids=bids, asks=asks, received_at=received_at, metadata={"metrics": metrics})


def test_register_signal_returns_payload(cache_manager: DomCacheManager) -> None:
    tracker = DomSignalTracker(cache_manager, evaluation_delay_seconds=5, price_move_threshold=0.01)

    metrics = {"timestamp": 1_000.0, "mid_price": 100.0}
    payload = tracker.register_signal("ES", "long", metrics)

    assert payload is not None
    assert payload["signal_type"] == "long"
    assert payload["signal_price"] == 100.0
    assert payload["outcome"] is None


def test_evaluate_updates_cache_after_delay(cache_manager: DomCacheManager) -> None:
    tracker = DomSignalTracker(cache_manager, evaluation_delay_seconds=0.1, price_move_threshold=0.01)

    base_timestamp = time.time() * 1000.0
    base_metrics = {"timestamp": base_timestamp, "mid_price": 100.0}
    payload = tracker.register_signal("ES", "long", base_metrics)
    assert payload is not None
    cache_manager.apply_update(_create_depth_update("ES", metrics={**base_metrics, **payload}))

    updates = tracker.evaluate_on_metrics("ES", {"timestamp": base_timestamp + 1_500.0, "mid_price": 101.5})

    assert len(updates) == 1
    update = updates[0]
    assert update["outcome"] == 1
    history = cache_manager.get_history("ES")
    assert history.metrics[-1]["outcome"] == 1
    assert history.metrics[-1]["outcome_price"] == 101.5


def test_evaluate_before_delay_returns_empty(cache_manager: DomCacheManager) -> None:
    tracker = DomSignalTracker(cache_manager, evaluation_delay_seconds=10, price_move_threshold=0.02)

    base_timestamp = time.time() * 1000.0
    base_metrics = {"timestamp": base_timestamp, "mid_price": 100.0}
    payload = tracker.register_signal("ES", "short", base_metrics)
    assert payload is not None
    cache_manager.apply_update(_create_depth_update("ES", metrics={**base_metrics, **payload}))

    updates = tracker.evaluate_on_metrics("ES", {"timestamp": base_timestamp + 500.0, "mid_price": 99.0})

    assert updates == []
    history = cache_manager.get_history("ES")
    assert history.metrics[-1]["outcome"] is None


def test_risk_rule_adjusts_threshold_and_tier(cache_manager: DomCacheManager) -> None:
    @dataclass
    class Rule:
        take_profit_price: float = 110.0
        stop_loss_price: float = 95.0
        max_loss_percent: float = 0.1

    def provider(symbol: str) -> tuple[Rule, float]:
        assert symbol == "ES"
        return Rule(), 50.0

    tracker = DomSignalTracker(
        cache_manager,
        evaluation_delay_seconds=0.1,
        price_move_threshold=0.2,
        risk_context_provider=provider,
    )

    base_timestamp = time.time() * 1000.0
    base_metrics = {"timestamp": base_timestamp, "mid_price": 100.0}
    payload = tracker.register_signal("ES", "long", base_metrics)
    assert payload is not None
    cache_manager.apply_update(_create_depth_update("ES", metrics={**base_metrics, **payload}))

    updates = tracker.evaluate_on_metrics("ES", {"timestamp": base_timestamp + 1_500.0, "mid_price": 108.0})

    assert len(updates) == 1
    update = updates[0]
    assert pytest.approx(update["outcome_threshold_pct"], rel=1e-6) == 0.05
    assert pytest.approx(update["outcome_point_value"], rel=1e-6) == 50.0
    assert pytest.approx(update["outcome_target_currency"], rel=1e-6) == 250.0
    assert update["outcome_tier"] == "big_win"
