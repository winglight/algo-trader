from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Sequence
from types import SimpleNamespace

import pytest

from src.common.market_data import MinuteBarAggregator
from src.data_layer import (
    BusSubscriptionToken,
    DataSourceError,
    DataSubscriptionRequest,
    DataSubscriptionToken,
    EventEnvelope,
    reset_data_source_manager,
)
from src.strategy.runtime import DomRuntimeTelemetryService

_CANDLE_SPEC = importlib.util.spec_from_file_location(
    "_candle_module",
    Path(__file__).resolve().parents[2] / "src" / "strategies" / "candle.py",
)
assert _CANDLE_SPEC is not None
_CANDLE_MODULE = importlib.util.module_from_spec(_CANDLE_SPEC)
sys.modules.setdefault("_candle_module", _CANDLE_MODULE)
assert _CANDLE_SPEC.loader is not None
_CANDLE_SPEC.loader.exec_module(_CANDLE_MODULE)
CandleSubscriptionStrategy = _CANDLE_MODULE.CandleSubscriptionStrategy


class RecordingCandleStrategy(CandleSubscriptionStrategy):
    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self.observed: List[Mapping[str, Any]] = []
        self.unified_candle_logs_enabled = True

    def _format_unified_candle_log(
        self, candle: Mapping[str, Any]
    ) -> tuple[str, Mapping[str, Any]] | None:
        if not getattr(self, "unified_candle_logs_enabled", True):
            return None
        return (
            "Recording candle processed",
            {
                "end": candle.get("end"),
                "close": candle.get("close"),
                "volume": candle.get("volume"),
            },
        )

    def on_candle(self, candle: Mapping[str, Any]) -> None:
        self.observed.append(dict(candle))


class GuardedCandleStrategy(CandleSubscriptionStrategy):
    def __post_init__(self) -> None:  # noqa: D401 - reuse parent docs
        super().__post_init__()
        self.cooldown_seconds = 10.0
        self.signal_frequency_seconds = 30.0
        self.max_loss_streak = 2
        self._test_monotonic = 0.0
        self._test_wall = 0.0

    def _monotonic_now(self) -> float:
        return self._test_monotonic

    def _wall_clock_now(self) -> float:
        return self._test_wall

    def advance(self, *, monotonic: float = 0.0, wall: float = 0.0) -> None:
        self._test_monotonic += monotonic
        self._test_wall += wall


def _phase(snapshot: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    return next(phase for phase in snapshot["phases"] if phase["name"] == name)


def _assert_candle_label(snapshot: Mapping[str, Any]) -> None:
    assert snapshot["summary"]["data_label"] == "Candle"
    assert snapshot["summary"]["data_label_display"] == "Candle"
    assert snapshot["data_push"]["data_label"] == "Candle"
    assert snapshot["data_push"]["data_label_display"] == "Candle"


def _parameter(names: Sequence[Mapping[str, Any]], target: str) -> Mapping[str, Any] | None:
    for entry in names:
        if entry.get("name") == target:
            return entry
    return None


def test_queue_order_guards_and_breaker_behaviour() -> None:
    strategy = GuardedCandleStrategy(name="guarded", symbol="ES")

    order = {"side": "BUY", "quantity": 1.0}

    assert strategy.queue_order(order) is True
    assert strategy.queue_order(order) is False  # cooldown active

    strategy.advance(monotonic=9.0)
    assert strategy.queue_order(order) is False  # still cooling down

    strategy.advance(monotonic=1.0)
    assert strategy.queue_order(order) is False  # frequency guard still active

    strategy.advance(wall=31.0)
    assert strategy.queue_order(order) is True

    strategy.record_trade_result(-1.0)
    assert strategy.breaker_tripped is False
    strategy.record_trade_result(-1.0)
    assert strategy.breaker_tripped is True
    assert strategy.queue_order(order) is False  # breaker blocks orders
    strategy.record_trade_result(5.0)
    assert strategy.breaker_tripped is False
    strategy.advance(monotonic=10.0, wall=40.0)
    assert strategy.queue_order(order) is True


def test_candle_description_includes_guard_parameters() -> None:
    strategy = GuardedCandleStrategy(name="describe-guard", symbol="ES")
    params = strategy.describe()["parameters"]
    assert _parameter(params, "cooldown_seconds") is not None
    assert _parameter(params, "signal_frequency_seconds") is not None
    assert _parameter(params, "max_loss_streak") is not None


class FakeEventBus:
    def __init__(self) -> None:
        self.callbacks: Dict[str, Callable[[EventEnvelope], Any]] = {}
        self.counter = 0
        self.emissions: List[tuple[str, Mapping[str, Any], str]] = []

    def subscribe(
        self, pattern: str, callback: Callable[[EventEnvelope], Any]
    ) -> BusSubscriptionToken:
        identifier = f"token-{self.counter}"
        self.counter += 1
        self.callbacks[identifier] = callback
        return BusSubscriptionToken(topic=pattern, identifier=identifier)

    def unsubscribe(self, token: BusSubscriptionToken) -> None:
        self.callbacks.pop(token.identifier, None)

    def emit(self, topic: str, payload: Mapping[str, Any], *, symbol: str) -> None:
        envelope = EventEnvelope(topic=topic, symbol=symbol, payload=dict(payload), ts_ns=1)
        self.emissions.append((topic, dict(payload), symbol))
        for callback in list(self.callbacks.values()):
            callback(envelope)


class FakeDataLayerManager:
    def __init__(
        self,
        history: Sequence[Mapping[str, Any]] | None = None,
        history_error: Exception | None = None,
    ) -> None:
        self.event_bus = FakeEventBus()
        self.history_calls: List[DataSubscriptionRequest] = []
        self.subscribe_calls: List[DataSubscriptionRequest] = []
        self.unsubscribe_calls: List[DataSubscriptionToken] = []
        self._history = list(history or [])
        self._available = True
        self._counter = 0
        self._history_error = history_error

    @property
    def available(self) -> bool:
        return self._available

    @available.setter
    def available(self, value: bool) -> None:
        self._available = value

    def set_history(self, history: Sequence[Mapping[str, Any]]) -> None:
        self._history = list(history)

    def set_history_error(self, error: Exception | None) -> None:
        self._history_error = error

    async def history(self, request: DataSubscriptionRequest) -> Sequence[Mapping[str, Any]]:
        self.history_calls.append(request)
        if self._history_error is not None:
            raise self._history_error
        return list(self._history)

    async def subscribe(self, request: DataSubscriptionRequest) -> DataSubscriptionToken:
        self.subscribe_calls.append(request)
        if not self._available:
            raise DataSourceError("IBKR connection is not active")
        self._counter += 1
        token = DataSubscriptionToken(
            channel=request.channel,
            symbol=request.symbol,
            identifier=(request.symbol or "").upper(),
            options=request.options,
        )
        return token

    async def unsubscribe(self, token: DataSubscriptionToken) -> None:
        self.unsubscribe_calls.append(token)


class FakeConnectionManager:
    def __init__(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def set_connected(self, value: bool) -> None:
        self._connected = value


def test_unified_subscription_loads_history_and_handles_events(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        history = [
            {
                "symbol": "ES",
                "start": datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc),
                "open": 100.0,
                "high": 101.0,
                "low": 99.5,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": True,
            }
        ]
        manager = FakeDataLayerManager(history)
        events: List[Mapping[str, Any]] = []
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="unified", symbol="ES")
        strategy.redis_channel_prefix = "feed."
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        strategy_id = strategy._telemetry_strategy_id()
        expected_channel = "feed.market.bar-ES"
        assert manager.history_calls
        assert all(request.channel == expected_channel for request in manager.history_calls)
        assert manager.subscribe_calls
        assert all(request.channel == expected_channel for request in manager.subscribe_calls)
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert _phase(snapshot, "subscription")["status"] == "connected"
        candles = strategy.get_candles()
        assert len(candles) == 1
        assert candles[0]["is_closed"] is True

        bar_payload = {
            "timestamp": datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc).isoformat(),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.0,
            "volume": 8.0,
        }
        payload = {
            "symbol": "ES",
            "timeframe": "bar_1m",
            "bar": bar_payload,
            "is_snapshot": False,
        }
        topic = f"market.bar.{strategy.interval}-{strategy.symbol}"
        manager.event_bus.emit(topic=topic, payload=payload, symbol="ES")
        await asyncio.sleep(0)

        assert manager.event_bus.emissions
        assert manager.event_bus.emissions[-1][0] == topic
        assert strategy.observed
        assert events
        dispatched = events[-1]
        assert dispatched["symbol"] == "ES"
        assert dispatched["is_closed"] is True
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert snapshot["summary"]["processed_count"] == 1
        aggregation = _phase(snapshot, "aggregation")
        assert aggregation["metrics"]["tick_count"] == 1
        dispatch_state = _phase(snapshot, "dispatch")
        assert dispatch_state["metrics"]["candle_count"] == 1
        assert dispatch_state["metrics"]["last_volume"] == pytest.approx(8.0)

        assert strategy.stop() is True
        assert manager.unsubscribe_calls
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert snapshot["summary"]["is_receiving_data"] is False

    asyncio.run(_run())


def test_exit_fixed_rr_levels() -> None:
    strategy = CandleSubscriptionStrategy(name="TestFixedRR")
    strategy.configure_exit({"mode": "fixed_rr", "rr_ratio": 2.0, "risk_amount": 50.0})
    result = strategy.evaluate_exit_signal(
        position=5,
        entry_price=100.0,
        account_equity=None,
        bar={"close": 100.0},
        is_dom=False,
    )
    assert result is not None
    assert result.mode.value == "fixed_rr"
    assert result.stop_loss == pytest.approx(90.0)
    assert result.take_profit == pytest.approx(120.0)


def test_exit_atr_levels() -> None:
    strategy = CandleSubscriptionStrategy(name="TestATR")
    strategy.configure_exit({"mode": "atr", "atr_length": 1, "atr_multiplier": 1.0, "rr_ratio": 2.0})
    result = strategy.evaluate_exit_signal(
        position=5,
        entry_price=100.0,
        account_equity=None,
        bar={"high": 112.0, "low": 108.0, "close": 110.0},
        is_dom=False,
    )
    assert result is not None
    assert result.mode.value == "atr"
    assert result.stop_loss == pytest.approx(96.0)
    assert result.take_profit == pytest.approx(108.0)


def test_exit_trailing_atr_levels() -> None:
    strategy = CandleSubscriptionStrategy(name="TestTrailingATR")
    strategy.configure_exit({"mode": "trailing_atr", "atr_length": 1, "trailing_multiplier": 1.0, "rr_ratio": 2.0})
    result = strategy.evaluate_exit_signal(
        position=5,
        entry_price=100.0,
        account_equity=None,
        bar={"high": 112.0, "low": 108.0, "close": 110.0},
        is_dom=False,
    )
    assert result is not None
    assert result.mode.value == "trailing_atr"
    assert result.stop_loss == pytest.approx(106.0)
    assert result.take_profit == pytest.approx(108.0)


def test_unified_handler_logs_aggregation_phase_and_legacy_unchanged() -> None:
    telemetry = DomRuntimeTelemetryService(stale_after=timedelta(seconds=10), max_logs=10)
    strategy = RecordingCandleStrategy(name="telemetry-unified", symbol="ES")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    bar_time = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    bar_payload = {
        "timestamp": bar_time.isoformat(),
        "open": 100.0,
        "high": 101.0,
        "low": 99.5,
        "close": 101.0,
        "volume": 8.0,
        "is_closed": True,
    }
    envelope = EventEnvelope(
        topic="market.bar.1m-ES",
        symbol="ES",
        payload={
            "symbol": "ES",
            "timeframe": "bar_1m",
            "bar": bar_payload,
            "is_snapshot": False,
        },
        ts_ns=int(bar_time.timestamp() * 1_000_000_000),
    )

    strategy._handle_candle_event(envelope)

    strategy_id = strategy._telemetry_strategy_id()
    snapshot = telemetry.snapshot(strategy_id)
    aggregation_phase = _phase(snapshot, "aggregation")
    assert aggregation_phase["logs"], "expected aggregation-phase log entry for unified candle"
    unified_log = aggregation_phase["logs"][-1]
    assert unified_log["message"] == "Recording candle processed"
    assert unified_log["details"]["volume"] == pytest.approx(8.0)
    assert unified_log["details"]["close"] == pytest.approx(101.0)
    assert unified_log["details"]["end"] == (
        bar_time + timedelta(minutes=1)
    ).isoformat()
    dispatch_phase = _phase(snapshot, "dispatch")
    assert not dispatch_phase["logs"], "dispatch phase should remain quiet until orders are emitted"

    silent_strategy = RecordingCandleStrategy(name="telemetry-silent", symbol="ES")
    silent_strategy.set_dependencies(runtime_telemetry=telemetry)
    silent_strategy._telemetry_start_session()
    silent_strategy.unified_candle_logs_enabled = False
    silent_strategy._handle_candle_event(envelope)

    silent_snapshot = telemetry.snapshot(silent_strategy._telemetry_strategy_id())
    silent_aggregation = _phase(silent_snapshot, "aggregation")
    assert not silent_aggregation["logs"], "aggregation logs should only exist when hook returns data"

    legacy_events: List[Mapping[str, Any]] = []
    legacy_telemetry = DomRuntimeTelemetryService(
        stale_after=timedelta(seconds=10), max_logs=10
    )

    async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
        legacy_events.append(dict(payload))

    legacy = RecordingCandleStrategy(name="telemetry-legacy", symbol="ES")
    legacy.set_dependencies(event_dispatcher=dispatcher, runtime_telemetry=legacy_telemetry)
    legacy._telemetry_start_session()

    candle_start = datetime(2024, 1, 1, 0, 5, tzinfo=timezone.utc)
    candle_payload = {
        "symbol": "ES",
        "interval": "1m",
        "start": candle_start,
        "end": candle_start + timedelta(minutes=1),
        "open": 101.0,
        "high": 102.0,
        "low": 100.5,
        "close": 101.5,
        "volume": 5.0,
        "is_closed": True,
    }

    asyncio.run(legacy._dispatch_closed(candle_payload))

    assert legacy_events, "legacy dispatcher should still receive closed candles"
    legacy_snapshot = legacy_telemetry.snapshot(legacy._telemetry_strategy_id())
    legacy_dispatch = _phase(legacy_snapshot, "dispatch")
    assert legacy_dispatch["logs"], "legacy dispatch should still log dispatch events"
    assert legacy_dispatch["logs"][-1]["message"] == "Closed candle dispatched"
    assert all(
        entry["message"] != "Unified candle dispatched" for entry in legacy_dispatch["logs"]
    )


def test_dispatch_phase_logs_only_on_order_execution_events() -> None:
    telemetry = DomRuntimeTelemetryService(stale_after=timedelta(seconds=10), max_logs=5)
    events: List[Mapping[str, Any]] = []

    async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
        events.append(dict(payload))

    strategy = RecordingCandleStrategy(name="dispatch-telemetry", symbol="ES")
    strategy.set_dependencies(event_dispatcher=dispatcher, runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    candle_end = datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc)
    candle_payload = {
        "symbol": "ES",
        "interval": "1m",
        "start": candle_end - timedelta(minutes=1),
        "end": candle_end,
        "close": 101.0,
        "volume": 8.0,
        "is_closed": True,
    }

    strategy._invoke_candle_handlers(candle_payload)
    strategy_id = strategy._telemetry_strategy_id()
    snapshot = telemetry.snapshot(strategy_id)
    dispatch_phase = next(
        (phase for phase in snapshot["phases"] if phase["name"] == "dispatch"),
        None,
    )
    if dispatch_phase is not None:
        assert not dispatch_phase["logs"], "dispatch logs should be suppressed without orders"

    order_payload = {"symbol": "ES", "side": "BUY", "quantity": 2, "type": "MKT"}
    assert strategy.queue_order(order_payload) is True

    strategy._invoke_candle_handlers(candle_payload)
    assert events, "dispatcher coroutine should have been scheduled"
    snapshot = telemetry.snapshot(strategy_id)
    dispatch_phase = _phase(snapshot, "dispatch")
    assert dispatch_phase["logs"], "expected execution log when orders are queued"
    log_entry = dispatch_phase["logs"][-1]
    assert log_entry["message"] == "Dispatching candle with queued orders"
    details = log_entry["details"]
    assert details["queued_orders"] == 1
    assert details["last_order_side"] == "BUY"
    assert details["last_order_quantity"] == pytest.approx(2)


def test_unified_subscription_requests_refresh_when_bar_stream_missing(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager([])
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )
        refresh_calls: List[str] = []
        ensure_results = [False, True]

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            return None

        async def ensure_stream_active(strategy_id: str, stream: str) -> bool:
            assert stream == "bar"
            return ensure_results.pop(0) if ensure_results else True

        async def refresh_subscription(strategy_id: str) -> bool:
            refresh_calls.append(strategy_id)
            return True

        facade = SimpleNamespace(
            ensure_stream_active=ensure_stream_active,
            refresh_subscription=refresh_subscription,
        )

        strategy = RecordingCandleStrategy(name="health", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
            market_data_subscription_health=facade,
        )
        strategy._telemetry_start_session()
        strategy._use_unified_data = True
        strategy._sync_required_market_streams()
        strategy._ensure_unified_subscription()

        assert refresh_calls == ["health"]
        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        subscription_phase = _phase(snapshot, "subscription")
        assert subscription_phase["status"] == "waiting"
        assert subscription_phase["status_code"] == "awaiting_bar_stream"
        metrics = subscription_phase["metrics"]
        assert metrics.get("stream_status") == "missing"
        assert metrics.get("missing_stream") == "bar"
        summary = snapshot["summary"]
        assert summary["is_receiving_data"] is False
        assert summary["awaiting_data"] is True

        telemetry.record_dom_snapshot(strategy_id)
        await strategy._check_bar_stream_health()

        assert refresh_calls == ["health"]
        recovery_snapshot = telemetry.snapshot(strategy_id)
        recovery_phase = _phase(recovery_snapshot, "subscription")
        assert recovery_phase["status"] == "connected"
        assert recovery_phase["status_code"] == "subscribed"
        recovery_metrics = recovery_phase["metrics"]
        assert recovery_metrics.get("stream_status") == "active"
        recovery_summary = recovery_snapshot["summary"]
        assert recovery_summary["is_receiving_data"] is True
        assert recovery_summary["awaiting_data"] is False

    asyncio.run(_run())


def test_unified_subscription_aggregates_one_minute_bars(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager([])
        events: List[Mapping[str, Any]] = []
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        helper_calls: List[Mapping[str, Any]] = []
        original_helper = MinuteBarAggregator._normalise_record

        def _record_helper(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
            helper_calls.append(dict(record))
            return original_helper(record)

        monkeypatch.setattr(
            MinuteBarAggregator,
            "_normalise_record",
            staticmethod(_record_helper),
        )

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(
            name="aggregated", symbol="ES", interval="5m"
        )
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        topic = f"market.bar.{strategy.interval}-{strategy.symbol}"
        base = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
        bars = [
            {"open": 100.0, "high": 100.5, "low": 99.8, "close": 100.2, "volume": 1.0},
            {"open": 100.2, "high": 100.7, "low": 100.1, "close": 100.6, "volume": 1.5},
            {"open": 100.6, "high": 101.0, "low": 100.4, "close": 100.9, "volume": 0.8},
            {"open": 100.9, "high": 101.2, "low": 100.5, "close": 100.7, "volume": 2.0},
            {"open": 100.7, "high": 100.9, "low": 100.3, "close": 100.4, "volume": 1.2},
            {"open": 100.4, "high": 100.8, "low": 100.0, "close": 100.5, "volume": 1.0},
        ]
        for index, bar in enumerate(bars):
            timestamp = (base + timedelta(minutes=index)).isoformat()
            payload = {
                "symbol": "ES",
                "timeframe": "bar_1m",
                "bar": {"timestamp": timestamp, **bar},
                "is_snapshot": False,
            }
            manager.event_bus.emit(topic=topic, payload=payload, symbol="ES")
            await asyncio.sleep(0)

        assert len(events) == 1
        assert len(strategy.observed) == 1
        aggregated = strategy.observed[-1]
        assert aggregated["interval"] == "5m"
        assert aggregated["start"] == base.isoformat()
        assert aggregated["end"] == (base + timedelta(minutes=5)).isoformat()
        assert aggregated["open"] == pytest.approx(100.0)
        assert aggregated["close"] == pytest.approx(100.4)
        assert aggregated["high"] == pytest.approx(101.2)
        assert aggregated["low"] == pytest.approx(99.8)
        assert aggregated["volume"] == pytest.approx(6.5)

        dispatched = events[-1]
        assert dispatched["interval"] == "5m"
        assert dispatched["start"] == aggregated["start"]
        assert dispatched["end"] == aggregated["end"]
        assert dispatched["volume"] == pytest.approx(6.5)

        assert len(helper_calls) == len(bars)

        assert strategy.stop() is True

    asyncio.run(_run())


def test_unified_subscription_continues_when_history_unavailable(
    monkeypatch, caplog
):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager(
            history_error=DataSourceError("historical service unavailable")
        )
        events: List[Mapping[str, Any]] = []
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="live-only", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        caplog.set_level(logging.WARNING)
        assert strategy.start() is True
        assert manager.subscribe_calls
        assert manager.history_calls
        expected_channel = "market.bar-ES"
        assert all(request.channel == expected_channel for request in manager.subscribe_calls)
        assert all(request.channel == expected_channel for request in manager.history_calls)
        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        subscription_phase = _phase(snapshot, "subscription")
        assert subscription_phase["status"] == "warning"
        assert (
            subscription_phase["status_code"] == "historical_backfill_unavailable"
        )
        assert any(
            "history unavailable" in record.message.lower()
            for record in caplog.records
        )
        assert not strategy.get_candles()

        bar_payload = {
            "timestamp": datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc).isoformat(),
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.0,
            "volume": 8.0,
            "is_closed": True,
        }
        topic = f"market.bar-{strategy.symbol}"
        manager.event_bus.emit(
            topic=topic,
            payload={"symbol": "ES", "bar": bar_payload},
            symbol="ES",
        )
        await asyncio.sleep(0)

        assert events
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        subscription_phase = _phase(snapshot, "subscription")
        assert subscription_phase["status"] == "connected"
        assert subscription_phase["status_code"] == "subscribed"

        assert strategy.stop() is True

    asyncio.run(_run())


def test_unified_subscription_retries_until_connection_restored(monkeypatch, caplog):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager()
        manager.available = False
        connection = FakeConnectionManager()
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        strategy = RecordingCandleStrategy(name="retry", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=lambda *_: None,
            data_layer_manager=manager,
            connection_manager=connection,
            runtime_telemetry=telemetry,
        )

        caplog.set_level(logging.WARNING)
        assert strategy.start() is True
        assert strategy._subscription_retry_thread is not None
        assert strategy._data_layer_subscription is None
        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        subscription_phase = _phase(snapshot, "subscription")
        assert subscription_phase["status"] == "waiting"
        assert subscription_phase["status_code"] in {
            "awaiting_connection",
            "retrying",
        }
        assert any("IBKR is not connected" in record.message for record in caplog.records)

        manager.available = True
        connection.set_connected(True)
        await asyncio.sleep(2.2)

        assert strategy._data_layer_subscription is not None
        assert manager.subscribe_calls
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert _phase(snapshot, "subscription")["status"] == "connected"
        assert any(
            entry["message"] == "Unified candle subscription restored"
            for entry in snapshot["logs"]
        )

        assert strategy.stop() is True

    asyncio.run(_run())


def test_unified_subscription_initialisation_error(monkeypatch, caplog):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager()

        async def failing_subscribe(request: DataSubscriptionRequest) -> DataSubscriptionToken:
            raise DataSourceError("upstream failure")

        manager.subscribe = failing_subscribe  # type: ignore[assignment]
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        strategy = RecordingCandleStrategy(name="error", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=lambda *_: None,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        caplog.set_level(logging.ERROR)
        assert strategy.start() is False
        assert any("Failed to initialise candle subscription" in record.message for record in caplog.records)
        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        subscription_state = _phase(snapshot, "subscription")
        assert subscription_state["status"] == "failed"
        assert any(
            entry["message"].startswith("Unified candle subscription failed")
            for entry in snapshot["logs"]
        )

    asyncio.run(_run())


def test_unified_mode_without_manager_falls_back_to_legacy(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        reset_data_source_manager()
        pubsub = FakePubSub()
        events: List[Mapping[str, Any]] = []
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="fallback", symbol="ES")
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        assert strategy._use_unified_data is False

        now = datetime.now(timezone.utc)
        pubsub.publish(
            {
                "symbol": "ES",
                "last": 100.0,
                "last_size": 2.0,
                "timestamp": now.isoformat(),
            }
        )
        later = now + timedelta(minutes=1, seconds=1)
        pubsub.publish(
            {
                "symbol": "ES",
                "last": 101.0,
                "last_size": 1.5,
                "timestamp": later.isoformat(),
            }
        )

        await asyncio.sleep(0.1)

        assert any(event.get("is_closed") for event in events)
        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        subscription_state = _phase(snapshot, "subscription")
        assert subscription_state["metrics"]["mode"] == "legacy"
        assert subscription_state["status"] in {"connected", "listening"}

        assert strategy.stop() is True
        await pubsub.close()

    asyncio.run(_run())


class _Sentinel:
    pass


_SENTINEL = _Sentinel()


class FakeStream:
    def __init__(self, queue: asyncio.Queue[Any]) -> None:
        self._queue = queue

    def __aiter__(self) -> "FakeStream":
        return self

    async def __anext__(self) -> Mapping[str, Any]:
        item = await self._queue.get()
        if item is _SENTINEL:
            raise StopAsyncIteration
        return item


class FakePubSub:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    async def listen(self, channel: str) -> FakeStream:
        return FakeStream(self.queue)

    def publish(self, message: Mapping[str, Any]) -> None:
        self.queue.put_nowait(dict(message))

    async def close(self) -> None:
        await self.queue.put(_SENTINEL)


def test_legacy_mode_continues_to_dispatch_events(monkeypatch):
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "legacy")
        pubsub = FakePubSub()
        events: List[Mapping[str, Any]] = []
        telemetry = DomRuntimeTelemetryService(
            stale_after=timedelta(seconds=10), max_logs=10
        )

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            events.append(dict(payload))

        strategy = RecordingCandleStrategy(name="legacy", symbol="ES")
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        strategy_id = strategy._telemetry_strategy_id()

        now = datetime.now(timezone.utc)
        pubsub.publish(
            {
                "symbol": "ES",
                "last": 100.0,
                "last_size": 5.0,
                "timestamp": now.isoformat(),
            }
        )
        later = now + timedelta(minutes=1, seconds=1)
        pubsub.publish(
            {
                "symbol": "ES",
                "last": 101.0,
                "last_size": 3.0,
                "timestamp": later.isoformat(),
            }
        )

        await asyncio.sleep(0.2)

        assert any(event.get("is_closed") for event in events)
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert snapshot["summary"]["processed_count"] == 2
        aggregation = _phase(snapshot, "aggregation")
        assert aggregation["metrics"]["tick_count"] == 2
        assert aggregation["metrics"]["last_volume"] == pytest.approx(3.0)
        dispatch_state = _phase(snapshot, "dispatch")
        assert dispatch_state["metrics"]["candle_count"] >= 1
        assert dispatch_state["metrics"]["last_volume"] == pytest.approx(5.0)

        assert strategy.stop() is True
        snapshot = telemetry.snapshot(strategy_id)
        _assert_candle_label(snapshot)
        assert snapshot["summary"]["is_receiving_data"] is False
        await pubsub.close()

    asyncio.run(_run())
