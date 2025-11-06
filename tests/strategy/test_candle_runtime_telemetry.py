from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, MutableMapping, Sequence

import pytest

from src.data_layer import (
    BusSubscriptionToken,
    DataSourceError,
    DataSubscriptionRequest,
    DataSubscriptionToken,
    EventEnvelope,
)
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies import candle as candle_module
from src.strategies.candle import CandleSubscriptionStrategy


class ManualClock:
    def __init__(self, start: datetime) -> None:
        self._current = start

    def now(self) -> datetime:
        return self._current

    def tick(self, seconds: float) -> None:
        self._current = self._current + timedelta(seconds=seconds)


class RecordingTelemetryService(DomRuntimeTelemetryService):
    """Telemetry service that records method calls for assertions."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        super().__init__(clock=clock, stale_after=timedelta(seconds=5), max_logs=20)
        self.calls: List[tuple[str, Any]] = []

    def log_event(self, strategy_id: Any, message: str, **kwargs: Any) -> None:  # type: ignore[override]
        self.calls.append(("log_event", message, kwargs))
        super().log_event(strategy_id, message, **kwargs)

    def set_phase_status(self, strategy_id: Any, phase: str, **kwargs: Any) -> None:  # type: ignore[override]
        self.calls.append(("set_phase_status", phase, kwargs))
        super().set_phase_status(strategy_id, phase, **kwargs)

    def update_phase_metrics(self, strategy_id: Any, phase: str, updates: Mapping[str, Any]) -> None:  # type: ignore[override]
        self.calls.append(("update_phase_metrics", phase, dict(updates)))
        super().update_phase_metrics(strategy_id, phase, updates)

    def record_data_event(self, strategy_id: Any, **kwargs: Any) -> datetime:  # type: ignore[override]
        timestamp = super().record_data_event(strategy_id, **kwargs)
        self.calls.append(("record_data_event", kwargs))
        return timestamp


class RecordingCandleStrategy(CandleSubscriptionStrategy):
    """Strategy subclass that stores dispatched candles for verification."""

    def __post_init__(self) -> None:  # noqa: D401 - reuse parent docs
        super().__post_init__()
        self.dispatched: List[Mapping[str, Any]] = []

    def on_candle(self, candle: Mapping[str, Any]) -> None:
        self.dispatched.append(dict(candle))


class FakeEventBus:
    def __init__(self) -> None:
        self._callbacks: Dict[str, Callable[[EventEnvelope], Any]] = {}
        self._counter = 0

    def subscribe(self, pattern: str, callback: Callable[[EventEnvelope], Any]) -> BusSubscriptionToken:
        identifier = f"token-{self._counter}"
        self._counter += 1
        self._callbacks[identifier] = callback
        return BusSubscriptionToken(topic=pattern, identifier=identifier)

    def unsubscribe(self, token: BusSubscriptionToken) -> None:
        self._callbacks.pop(token.identifier, None)

    def emit(self, topic: str, payload: Mapping[str, Any], *, symbol: str) -> None:
        envelope = EventEnvelope(topic=topic, symbol=symbol, payload=dict(payload), ts_ns=1)
        for callback in list(self._callbacks.values()):
            callback(envelope)


class FakeDataLayerManager:
    def __init__(self, history: Sequence[Mapping[str, Any]] | None = None) -> None:
        self.event_bus = FakeEventBus()
        self.history_calls: List[DataSubscriptionRequest] = []
        self.subscribe_calls: List[DataSubscriptionRequest] = []
        self.unsubscribe_calls: List[DataSubscriptionToken] = []
        self._history = list(history or [])
        self._available = True
        self._counter = 0

    async def history(self, request: DataSubscriptionRequest) -> Sequence[Mapping[str, Any]]:
        self.history_calls.append(request)
        return list(self._history)

    async def subscribe(self, request: DataSubscriptionRequest) -> DataSubscriptionToken:
        self.subscribe_calls.append(request)
        if not self._available:
            raise DataSourceError("IBKR connection is not active")
        self._counter += 1
        return DataSubscriptionToken(
            channel=request.channel,
            symbol=request.symbol,
            identifier=f"token-{self._counter}",
            options=request.options,
        )

    async def unsubscribe(self, token: DataSubscriptionToken) -> None:
        self.unsubscribe_calls.append(token)


@pytest.fixture()
def clock() -> ManualClock:
    return ManualClock(datetime(2024, 1, 1, tzinfo=timezone.utc))


@pytest.fixture()
def telemetry(clock: ManualClock) -> RecordingTelemetryService:
    return RecordingTelemetryService(clock=clock.now)


def _phase(snapshot: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    return next(phase for phase in snapshot["phases"] if phase["name"] == name)


def test_candle_initial_status_uses_custom_prompt(
    clock: ManualClock, telemetry: RecordingTelemetryService
) -> None:
    strategy = RecordingCandleStrategy(name="initial-telemetry", symbol="ES")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()

    strategy_id = strategy._telemetry_strategy_id()
    snapshot = telemetry.snapshot(strategy_id)

    reason = snapshot["data_push"]["status_reason"]
    cause = snapshot["data_push"]["status_cause"]

    assert reason == "Awaiting first candle/bar data"
    assert cause == "Awaiting first candle/bar data"
    assert snapshot["data_push"]["status_cause_code"] == "awaiting_data"
    assert snapshot["summary"]["data_label"] == "Candle"
    assert snapshot["summary"]["data_label_display"] == "Candle"
    assert snapshot["data_push"]["data_label"] == "Candle"
    assert snapshot["data_push"]["data_label_display"] == "Candle"
    assert "DOM" not in reason
    assert "DOM" not in (cause or "")
    assert all("DOM" not in entry["message"] for entry in snapshot["logs"])


def test_candle_stale_status_uses_custom_template(
    clock: ManualClock, telemetry: RecordingTelemetryService
) -> None:
    strategy = RecordingCandleStrategy(name="stale-telemetry", symbol="ES")
    strategy.set_dependencies(runtime_telemetry=telemetry)
    strategy._telemetry_start_session()
    strategy_id = strategy._telemetry_strategy_id()

    telemetry.record_data_event(strategy_id)
    clock.tick(6)

    snapshot = telemetry.snapshot(strategy_id)
    message = snapshot["data_push"]["status_reason"]

    assert message == "No candle/bar data received for 6.0 seconds"
    assert snapshot["summary"]["data_label"] == "Candle"
    assert snapshot["data_push"]["data_label"] == "Candle"
    assert "DOM" not in message
    assert any("candle/bar" in entry["message"] for entry in snapshot["logs"])


def test_unified_candle_telemetry_populates_phase_metrics_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
) -> None:
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager()
        dispatched: List[Mapping[str, Any]] = []

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            dispatched.append(dict(payload))

        strategy = RecordingCandleStrategy(name="unified-telemetry", symbol="ES")
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        strategy_id = strategy._telemetry_strategy_id()

        bar_payload = {
            "timestamp": datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.5,
            "close": 100.5,
            "volume": 10.0,
        }
        payload = {
            "symbol": "ES",
            "timeframe": "bar_1m",
            "bar": bar_payload,
            "is_snapshot": False,
        }
        channel = strategy._resolve_bar_channel()
        manager.event_bus.emit(topic=channel, payload=payload, symbol="ES")
        await asyncio.sleep(0)

        assert dispatched
        snapshot = telemetry.snapshot(strategy_id)
        subscription = _phase(snapshot, strategy._PHASE_SUBSCRIPTION)
        aggregation = _phase(snapshot, strategy._PHASE_AGGREGATION)
        dispatch = _phase(snapshot, strategy._PHASE_DISPATCH)

        assert subscription["status"] == "connected"
        assert subscription["metrics"]["mode"] == "unified"
        assert aggregation["metrics"]["tick_count"] == 1
        assert dispatch["metrics"]["candle_count"] == 1
        assert any(call[0] == "record_data_event" for call in telemetry.calls)
        assert any(log["message"].startswith("Unified candle subscription") for log in snapshot["logs"])
        assert len(snapshot["logs"]) <= 20
        assert all(len(phase["logs"]) <= 20 for phase in snapshot["phases"])

        strategy.stop()

    asyncio.run(_run())


def test_legacy_candle_telemetry_populates_phase_metrics_and_logs(
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "legacy")
        strategy = RecordingCandleStrategy(name="legacy-telemetry", symbol="ES")
        errors: List[Exception] = []

        async def failing_dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            errors.append(RuntimeError("dispatch failure"))
            raise errors[-1]

        strategy.set_dependencies(
            event_dispatcher=failing_dispatcher,
            runtime_telemetry=telemetry,
        )

        strategy._telemetry_start_session()
        strategy._telemetry_set_phase_status(
            strategy._PHASE_AGGREGATION, status="idle", status_code="awaiting_data"
        )
        strategy._telemetry_set_phase_status(
            strategy._PHASE_DISPATCH, status="idle", status_code="awaiting_data"
        )
        strategy._telemetry_update_phase_metrics(
            strategy._PHASE_AGGREGATION,
            tick_count=0,
            last_tick_at=None,
            last_volume=0.0,
        )
        strategy._telemetry_update_phase_metrics(
            strategy._PHASE_DISPATCH,
            candle_count=0,
            last_candle_end=None,
            last_close=None,
            last_volume=0.0,
        )

        start = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
        first_tick = {
            "symbol": "ES",
            "timestamp": start,
            "last": 100.0,
            "last_size": 1.0,
        }
        second_tick = {
            "symbol": "ES",
            "timestamp": start + timedelta(minutes=1),
            "last": 101.0,
            "last_size": 2.0,
        }

        event = await strategy._process_tick(first_tick)
        assert event is not None and event["is_closed"] is False
        await strategy._process_tick(second_tick)

        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        aggregation = _phase(snapshot, strategy._PHASE_AGGREGATION)
        dispatch = _phase(snapshot, strategy._PHASE_DISPATCH)

        assert aggregation["status"] == "receiving"
        assert aggregation["metrics"]["tick_count"] == 2
        assert dispatch["metrics"]["candle_count"] == 1
        assert dispatch["status"] == "dispatching"
        assert any(
            log["message"] == "Failed to dispatch closed candle" for log in dispatch["logs"]
        )
        assert len(snapshot["logs"]) <= 20
        assert all(len(phase["logs"]) <= 20 for phase in snapshot["phases"])
        assert any(call[1] == strategy._PHASE_AGGREGATION for call in telemetry.calls if call[0] == "update_phase_metrics")
        assert any(call[1] == strategy._PHASE_DISPATCH for call in telemetry.calls if call[0] == "update_phase_metrics")

        strategy._telemetry_stop_session("Legacy telemetry session complete")

    asyncio.run(_run())


def test_unified_subscription_retry_updates_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
) -> None:
    class RetryDataLayerManager(FakeDataLayerManager):
        async def subscribe(self, request: DataSubscriptionRequest) -> DataSubscriptionToken:  # type: ignore[override]
            raise DataSourceError("IBKR connection is not active")

    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    manager = RetryDataLayerManager()
    strategy = RecordingCandleStrategy(name="retry-telemetry", symbol="ES")
    retried: Dict[str, bool] = {"called": False}

    def fake_start_retry_thread() -> None:
        retried["called"] = True

    strategy.set_dependencies(
        event_dispatcher=lambda name, payload: None,
        data_layer_manager=manager,
        runtime_telemetry=telemetry,
    )

    strategy._start_retry_thread = fake_start_retry_thread  # type: ignore[assignment]
    strategy._cancel_retry_thread = lambda: None  # type: ignore[assignment]

    assert strategy.start() is True
    assert retried["called"] is True

    strategy_id = strategy._telemetry_strategy_id()
    snapshot = telemetry.snapshot(strategy_id)
    subscription = _phase(snapshot, strategy._PHASE_SUBSCRIPTION)

    assert subscription["status"] == "waiting"
    assert subscription["status_code"] == "awaiting_connection"
    assert subscription["status_reason"] == "Awaiting IBKR connection"
    assert (
        subscription["status_cause"]
        == "Unified candle subscription awaiting IBKR connection"
    )
    assert subscription["status_cause_code"] == "subscription_awaiting_connection"
    assert any(
        log["message"].startswith("Unified candle subscription awaiting IBKR connection")
        for log in snapshot["logs"]
    )
    assert snapshot["summary"]["processed_count"] == 0
    assert len(snapshot["logs"]) <= 20

    strategy.stop()


def test_unified_subscription_exception_updates_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
) -> None:
    class ExplodingDataLayerManager(FakeDataLayerManager):
        async def subscribe(self, request: DataSubscriptionRequest) -> DataSubscriptionToken:  # type: ignore[override]
            raise RuntimeError("boom")

    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    manager = ExplodingDataLayerManager()
    strategy = RecordingCandleStrategy(name="exception-telemetry", symbol="ES")

    strategy.set_dependencies(
        event_dispatcher=lambda name, payload: None,
        data_layer_manager=manager,
        runtime_telemetry=telemetry,
    )

    assert strategy.start() is False

    strategy_id = strategy._telemetry_strategy_id()
    snapshot = telemetry.snapshot(strategy_id)
    subscription = _phase(snapshot, strategy._PHASE_SUBSCRIPTION)

    assert subscription["status"] == "failed"
    assert subscription["status_code"] == "error"
    assert (
        subscription["status_reason"]
        == "Unexpected error during unified candle subscription initialisation"
    )
    assert (
        subscription["status_cause"]
        == "Unexpected error during unified candle subscription initialisation"
    )
    assert subscription["status_cause_code"] == "subscription_error"
    assert snapshot["data_push"]["status_reason"] == "Unified candle subscription failed during initialisation"
    assert any(
        log["message"].startswith("Unified candle subscription failed") for log in snapshot["logs"]
    )
    assert len(snapshot["logs"]) <= 20


def test_unified_history_replay_success_transitions_subscription_to_connected(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
) -> None:
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager([])
        loader_calls: list[tuple[DataSubscriptionRequest, Mapping[str, Any]]] = []

        async def fake_loader(
            manager_arg: Any,
            request: DataSubscriptionRequest,
            **kwargs: Any,
        ) -> list[Mapping[str, Any]]:
            loader_calls.append((request, kwargs))
            return [
                {
                    "symbol": "ES",
                    "timestamp": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.5,
                    "close": 100.5,
                    "volume": 10.0,
                }
            ]

        monkeypatch.setattr(candle_module, "load_history_with_backoff", fake_loader)

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            return None

        strategy = RecordingCandleStrategy(name="history-success", symbol="ES")
        strategy.history_retry_delay = 0.0
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        assert loader_calls, "expected history loader to be invoked"

        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        subscription = _phase(snapshot, strategy._PHASE_SUBSCRIPTION)

        assert subscription["status"] == "connected"
        metrics = subscription["metrics"]
        assert metrics.get("history_replay_count") == 1

        statuses = [
            call[2]["status"]
            for call in telemetry.calls
            if call[0] == "set_phase_status"
            and call[1] == strategy._PHASE_SUBSCRIPTION
        ]
        assert "connecting" in statuses
        assert statuses[-1] == "connected"

        strategy.stop()

    asyncio.run(_run())


def test_unified_history_replay_failure_marks_subscription_off(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    telemetry: RecordingTelemetryService,
) -> None:
    async def _run() -> None:
        monkeypatch.setenv("DATA_LAYER_MODE", "unified")
        manager = FakeDataLayerManager([])
        loader_calls: list[tuple[DataSubscriptionRequest, Mapping[str, Any]]] = []

        async def failing_loader(
            manager_arg: Any,
            request: DataSubscriptionRequest,
            **kwargs: Any,
        ) -> list[Mapping[str, Any]]:
            loader_calls.append((request, kwargs))
            raise DataSourceError("service unavailable")

        monkeypatch.setattr(candle_module, "load_history_with_backoff", failing_loader)

        async def dispatcher(name: str, payload: Mapping[str, Any]) -> None:
            return None

        strategy = RecordingCandleStrategy(name="history-failure", symbol="ES")
        strategy.history_retry_delay = 0.0
        strategy.set_dependencies(
            event_dispatcher=dispatcher,
            data_layer_manager=manager,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is False
        assert loader_calls, "expected history loader to be invoked"

        strategy_id = strategy._telemetry_strategy_id()
        snapshot = telemetry.snapshot(strategy_id)
        subscription = _phase(snapshot, strategy._PHASE_SUBSCRIPTION)

        assert subscription["status"] == "failed"
        assert subscription["status_code"] == "error"
        cause_text = subscription.get("status_cause") or ""
        assert "Historical backfill failed" in cause_text

        statuses = [
            call[2]["status"]
            for call in telemetry.calls
            if call[0] == "set_phase_status"
            and call[1] == strategy._PHASE_SUBSCRIPTION
        ]
        assert statuses[-1] == "failed"

        log_messages = [
            message
            for method, message, _details in telemetry.calls
            if method == "log_event"
        ]
        assert any("Historical backfill failed" in message for message in log_messages)

        strategy.stop()

    asyncio.run(_run())
