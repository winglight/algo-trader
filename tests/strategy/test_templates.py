import asyncio
from datetime import datetime, timezone
from typing import Any, Mapping

import pytest

from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategy.templates import DomMomentumStrategy, MeanReversionStrategy


class StubTelemetryService:
    def __init__(self) -> None:
        self.signals: list[tuple[str, str]] = []
        self.logs: list[dict[str, object]] = []

    def record_signal(self, identifier: str, side: str) -> None:
        self.signals.append((identifier, side))

    def log_event(
        self,
        identifier: str,
        message: str,
        *,
        level: str | None = None,
        tone: str | None = None,
        details: dict | None = None,
        phase: str | None = None,
    ) -> None:
        self.logs.append(
            {
                "identifier": identifier,
                "message": message,
                "level": level,
                "tone": tone,
                "details": details,
                "phase": phase,
            }
        )

    def set_phase_status(
        self,
        identifier: str,
        phase: str,
        *,
        status: str | None = None,
        message: str | None = None,
        details: Mapping[str, object] | None = None,
        **_: object,
    ) -> None:
        return None

    def update_phase_metrics(
        self,
        identifier: str,
        phase: str,
        metrics: Mapping[str, object],
        **_: object,
    ) -> None:
        return None

    def log_processing_step(
        self,
        identifier: str,
        *,
        step: str,
        metric: float | str | None = None,
        threshold: float | str | None = None,
        comparison: str | None = None,
        passed: bool | None = None,
        stage: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.logs.append(
            {
                "identifier": identifier,
                "step": step,
                "metric": metric,
                "threshold": threshold,
                "comparison": comparison,
                "passed": passed,
                "stage": stage,
                "details": details,
            }
        )


def test_dom_momentum_strategy_generates_signal():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-test")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy_id = strategy._telemetry_strategy_id()
    telemetry.start_session(strategy_id, symbol=strategy.symbol)

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 300,
                "ask_volume": 50,
                "symbol": "ES",
                "snapshot": {
                    "metadata": {
                        "subscription_id": "ES-DOM",
                        "symbol": "ESM4",
                        "sec_type": "FUT",
                        "exchange": "CME",
                    }
                },
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert len(orders) == 1
    order = orders[0]
    assert order["side"] == "BUY"
    assert order["reason"] == "dom-pressure"
    assert isinstance(order["quantity"], int)
    assert order["quantity"] == 1
    assert order["metadata"]["sec_type"] == "FUT"
    assert order["metadata"]["symbol"] == "ESM4"

    snapshot = telemetry.snapshot(strategy_id)
    assert snapshot["summary"]["threshold_hits"] == 1
    assert snapshot["summary"]["buy_signals"] == 1
    log_entry = next(
        (
            entry
            for entry in snapshot["logs"]
            if entry["message"] == "Adaptive momentum threshold triggered"
        ),
        None,
    )
    assert log_entry is not None
    assert log_entry["details"]["imbalance"] == 250.0
    assert log_entry["details"]["bid_volume"] == 300.0
    assert log_entry["details"]["ask_volume"] == 50.0
    assert log_entry["details"]["symbol"] == "ESM4"


def test_dom_momentum_strategy_truncates_fractional_quantity():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-fractional")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy.order_quantity = 2.75
    strategy_id = strategy._telemetry_strategy_id()
    telemetry.start_session(strategy_id, symbol=strategy.symbol)

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 300,
                "ask_volume": 50,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert len(orders) == 1
    order = orders[0]
    assert isinstance(order["quantity"], int)
    assert order["quantity"] == 2
    discarded = order["metadata"].get("quantity_fractional_discarded")
    assert discarded is not None
    assert discarded == pytest.approx(0.75)


def test_dom_momentum_strategy_uses_cached_telemetry_identifier():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-test")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy.cooldown_seconds = 0
    strategy._telemetry_start_session()
    candidates = strategy._telemetry_identifier_candidates()
    assert candidates, "expected telemetry candidates"
    session_key = candidates[0]

    async def scenario():
        first_event = {
            "type": "dom",
            "bid_volume": 320,
            "ask_volume": 50,
            "symbol": "ES",
            "snapshot": {
                "metadata": {
                    "subscription_id": "ES-DOM",
                    "symbol": "ESM4",
                    "sec_type": "FUT",
                    "exchange": "CME",
                }
            },
        }
        await strategy.on_market_event(first_event)
        await strategy.generate_orders()
        strategy.identifier = "orders-pipeline"
        await strategy.on_market_event(first_event)
        await strategy.generate_orders()

    asyncio.run(scenario())

    snapshot = telemetry.snapshot(session_key)
    assert snapshot["summary"]["threshold_hits"] == 2
    assert snapshot["summary"]["buy_signals"] == 2
    momentum_logs = [
        entry
        for entry in snapshot["logs"]
        if entry["message"] == "Adaptive momentum threshold triggered"
    ]
    assert len(momentum_logs) == 2


def test_dom_momentum_strategy_applies_regime_multipliers():
    strategy = DomMomentumStrategy(name="dom-regime")
    strategy.pressure_threshold = 100.0
    strategy.adaptive_threshold_enabled = False
    strategy.volatility_regime_breakpoints = (0.8, 1.2)
    strategy.volatility_regime_multipliers = {
        "low": 0.5,
        "normal": 1.0,
        "high": 2.0,
    }
    strategy.disabled_regimes = ()
    strategy._refresh_volatility_regime_settings()
    strategy._adaptive_threshold.apply_overrides({"volatility_scale": 0.6})

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 80,
                "ask_volume": 0,
                "total_bid_size": 80,
                "total_ask_size": 0,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert orders, "expected orders when multiplier reduces threshold"
    metadata = orders[0]["metadata"]
    assert metadata["volatility_regime"] == "low"
    assert metadata["threshold_multiplier"] == 0.5
    assert strategy._current_volatility_regime == "low"
    assert strategy._current_threshold_multiplier == 0.5


def test_dom_momentum_strategy_invokes_ml_filter_and_emits_signal():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-ml")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    captured_features: dict[str, float] = {}

    async def ml_filter(features: Mapping[str, float]) -> float:
        captured_features.clear()
        captured_features.update(features)
        return 0.9

    strategy.set_dependencies(ml_signal_filter=ml_filter)

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 300,
                "ask_volume": 50,
                "total_bid_size": 300,
                "total_ask_size": 50,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert orders, "expected dom_momentum to emit signal with ML filter enabled"
    order = orders[0]
    assert order["side"] == "BUY"
    assert order["metadata"]["ml_probability"] == pytest.approx(0.9)
    assert captured_features, "expected ML filter to receive feature payload"
    assert "quantity_scale" in captured_features


def test_dom_momentum_strategy_logs_ml_probability_rejection():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-ml-log")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    async def ml_filter(features: Mapping[str, float]) -> float:
        return 0.1

    strategy.set_dependencies(ml_signal_filter=ml_filter)

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 120,
                "ask_volume": 0,
                "total_bid_size": 120,
                "total_ask_size": 0,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert not orders, "ML rejection should suppress orders"
    snapshot = telemetry.snapshot(strategy._telemetry_strategy_id())
    log_entry = next(
        (entry for entry in snapshot["logs"] if entry["message"] == "ML probability below threshold; skipping trade"),
        None,
    )
    assert log_entry is not None, "expected telemetry log for ML rejection"
    assert log_entry["details"]["probability"] == pytest.approx(0.1)
    assert log_entry["details"]["threshold"] == pytest.approx(strategy.ml_probability_threshold)


def test_dom_momentum_strategy_respects_disabled_regimes():
    strategy = DomMomentumStrategy(name="dom-disabled")
    strategy.pressure_threshold = 50.0
    strategy.adaptive_threshold_enabled = False
    strategy.volatility_regime_breakpoints = (0.8, 1.2)
    strategy.volatility_regime_multipliers = {
        "low": 1.0,
        "normal": 1.0,
        "high": 1.0,
    }
    strategy.disabled_regimes = ("high",)
    strategy._refresh_volatility_regime_settings()
    strategy._adaptive_threshold.apply_overrides({"volatility_scale": 2.0})

    async def scenario():
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 200,
                "ask_volume": 0,
                "total_bid_size": 200,
                "total_ask_size": 0,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario())
    assert not orders, "expected no orders when regime is disabled"
    assert strategy._current_volatility_regime == "high"


def test_dom_momentum_strategy_accepts_percent_threshold_and_bidirectional_checks():
    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )
    strategy = DomMomentumStrategy(name="dom-percent")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy.cooldown_seconds = 0
    strategy.adaptive_threshold_enabled = False

    # Apply percent-style threshold and ensure it is normalised to fractional value
    applied = strategy.apply_parameter_updates({"pressure_threshold": "65%"})
    assert applied["pressure_threshold"] == pytest.approx(0.65)
    assert bool(getattr(strategy, "use_relative_imbalance", False)) is True

    async def scenario_buy():
        # Normalised imbalance ≈ (170-30)/(170+30) = 0.7 >= 0.65
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 170,
                "ask_volume": 30,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders = asyncio.run(scenario_buy())
    assert orders, "expected BUY signal when >= 65%"
    assert orders[0]["side"] == "BUY"
    assert orders[0]["metadata"]["adaptive_threshold"] == pytest.approx(0.65)

    async def scenario_sell():
        # Normalised imbalance ≈ (30-170)/(30+170) = -0.7 <= -0.65
        await strategy.on_market_event(
            {
                "type": "dom",
                "bid_volume": 30,
                "ask_volume": 170,
                "symbol": "ES",
            }
        )
        return await strategy.generate_orders()

    orders2 = asyncio.run(scenario_sell())
    assert orders2, "expected SELL signal when <= -65%"
    assert orders2[0]["side"] == "SELL"
    assert orders2[0]["metadata"]["adaptive_threshold"] == pytest.approx(0.65)


def test_mean_reversion_strategy_generates_orders():
    telemetry = StubTelemetryService()
    strategy = MeanReversionStrategy(name="mean-test")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy.cooldown_seconds = 0
    strategy.signal_frequency_seconds = 0
    strategy.order_quantity = 3.75

    def closed_candle(price: float) -> dict[str, Any]:
        return {
            "type": "candle",
            "close": price,
            "interval": "5m",
            "is_closed": True,
        }

    async def scenario():
        for price in range(100, 140):
            await strategy.on_market_event(closed_candle(float(price)))
        await strategy.on_market_event(closed_candle(160.0))
        first = await strategy.generate_orders()
        await strategy.on_market_event(closed_candle(130.0))
        await strategy.on_market_event(closed_candle(110.0))
        await strategy.on_market_event(closed_candle(90.0))
        second = await strategy.generate_orders()
        return first, second

    entry_orders, exit_orders = asyncio.run(scenario())
    assert entry_orders, "expected entry order"
    assert exit_orders, "expected exit order"
    assert entry_orders[0]["side"] in {"BUY", "SELL"}
    assert exit_orders[0]["reason"].startswith("mean-reversion-exit")
    expected_identifier = strategy._telemetry_strategy_id()
    assert telemetry.signals[:2] == [
        (expected_identifier, entry_orders[0]["side"]),
        (expected_identifier, exit_orders[0]["side"]),
    ]
    assert isinstance(entry_orders[0]["quantity"], int)
    assert isinstance(exit_orders[0]["quantity"], int)
    assert entry_orders[0]["quantity"] == 3
    assert exit_orders[0]["quantity"] == 3
    entry_metadata = entry_orders[0]["metadata"]
    exit_metadata = exit_orders[0]["metadata"]
    assert entry_metadata["quantity_requested_raw"] == pytest.approx(3.75)
    assert exit_metadata["quantity_requested_raw"] == pytest.approx(3.75)
    assert entry_metadata["quantity_fractional_discarded"] == pytest.approx(0.75)
    assert exit_metadata["quantity_fractional_discarded"] == pytest.approx(0.75)


def test_mean_reversion_ignores_intrabar_updates():
    strategy = MeanReversionStrategy(name="mean-test")
    strategy.cooldown_seconds = 0
    strategy.signal_frequency_seconds = 0

    def closed_candle(price: float) -> dict[str, Any]:
        return {
            "type": "candle",
            "close": price,
            "interval": "5m",
            "is_closed": True,
        }

    intrabar = {"type": "candle", "close": 500.0, "interval": "5m", "is_closed": False}

    async def scenario():
        warmup_prices = [100.0, 101.0] * 10
        for price in warmup_prices:
            await strategy.on_market_event(closed_candle(price))

        await strategy.on_market_event(intrabar)
        intrabar_orders = await strategy.generate_orders()

        await strategy.on_market_event(closed_candle(500.0))
        closed_orders = await strategy.generate_orders()
        return intrabar_orders, closed_orders

    intrabar_orders, closed_orders = asyncio.run(scenario())

    assert intrabar_orders == []
    assert closed_orders, "Expected closed 5m candle to trigger signal"


def test_mean_reversion_skips_duplicate_closed_candles():
    strategy = MeanReversionStrategy(name="mean-test")
    strategy.cooldown_seconds = 0
    strategy.signal_frequency_seconds = 0
    strategy.lookback = 3
    strategy.entry_zscore = 1.0
    strategy.exit_zscore = 0.5

    def closed_candle(price: float, end: int) -> dict[str, Any]:
        return {
            "type": "candle",
            "close": price,
            "interval": "5m",
            "is_closed": True,
            "end": end,
        }

    async def scenario():
        warmup = [
            closed_candle(100.0, 1),
            closed_candle(101.0, 2),
            closed_candle(102.0, 3),
        ]
        for candle in warmup:
            await strategy.on_market_event(candle)

        await strategy.on_market_event(closed_candle(104.0, 4))
        await strategy.on_market_event(closed_candle(104.0, 4))
        first_batch = await strategy.generate_orders()

        await strategy.on_market_event(closed_candle(98.0, 5))
        second_batch = await strategy.generate_orders()

        return first_batch, second_batch

    entry_orders, exit_orders = asyncio.run(scenario())

    assert len(entry_orders) == 1, "Expected only one entry from duplicate candle"
    assert entry_orders[0]["reason"].startswith("mean-reversion-entry")

    assert len(exit_orders) == 1, "Expected exit signal on new candle"
    assert exit_orders[0]["reason"].startswith("mean-reversion-exit")
