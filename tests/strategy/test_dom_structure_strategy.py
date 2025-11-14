import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Mapping

import pytest

from src.dom.service import DomLevel, DomSnapshot, DomSymbolConfig
from src.orders.models import OrderSide
from src.risk.engine import RiskDecision
from src.strategy.base import StrategyError
from src.strategy.orders_client import StrategyOrderExecutor, _get_metadata_value
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.dom import DOMSubscriptionStrategy
from src.strategies.templates import DomStructureStrategy
from src.server.market_data import MarketDataServiceUnavailable


async def _noop_dispatcher(*_args, **_kwargs) -> None:
    return None


class DummyDomService:
    def __init__(self) -> None:
        self.listeners: list[Callable[[DomSnapshot], Awaitable[None] | None]] = []
        self.started_symbols: list[DomSymbolConfig] = []
        self.stopped_symbols: list[str] = []
        self.running = True

    def register_listener(
        self, listener: Callable[[DomSnapshot], Awaitable[None] | None]
    ) -> Callable[[], None]:
        self.listeners.append(listener)

        def _remove() -> None:
            if listener in self.listeners:
                self.listeners.remove(listener)

        return _remove

    def is_running(self) -> bool:
        return self.running

    async def start(self) -> None:
        self.running = True

    async def start_symbol(self, config: DomSymbolConfig) -> None:
        self.started_symbols.append(config)

    async def stop_symbol(self, symbol: str) -> None:
        self.stopped_symbols.append(symbol)


class DummyPubSub:
    def __init__(self) -> None:
        self.channels: list[str] = []

    async def listen(self, channel: str):
        self.channels.append(channel)

        async def _generator():
            try:
                while True:
                    await asyncio.sleep(3600)
                    if False:  # pragma: no cover - generator placeholder
                        yield {}
            except asyncio.CancelledError:
                raise

        return _generator()


class _SingleSnapshotStream:
    def __init__(self, snapshot: Mapping[str, Any]) -> None:
        self._snapshot = dict(snapshot)
        self._yielded = False

    def __aiter__(self) -> "_SingleSnapshotStream":
        return self

    async def __anext__(self) -> Mapping[str, Any]:
        if self._yielded:
            raise StopAsyncIteration
        self._yielded = True
        return dict(self._snapshot)


class SnapshotPubSub:
    def __init__(self, snapshot: Mapping[str, Any]) -> None:
        self.snapshot = dict(snapshot)
        self.channels: list[str] = []

    async def listen(self, channel: str) -> _SingleSnapshotStream:
        self.channels.append(channel)
        return _SingleSnapshotStream(self.snapshot)


def test_dom_listener_processes_snapshot_updates_telemetry() -> None:
    asyncio.run(_run_dom_listener_processes_snapshot())


async def _run_dom_listener_processes_snapshot() -> None:
    strategy = DomStructureStrategy(name="dom-structure", symbol="ES")
    timestamp = datetime.now(timezone.utc)
    snapshot = {
        "subscription_id": strategy.subscription_id,
        "symbol": "ES",
        "timestamp": timestamp,
        "bids": ({"size": 5},),
        "asks": ({"size": 3},),
    }
    pubsub = SnapshotPubSub(snapshot)
    dispatcher_calls: list[tuple[str, Mapping[str, Any]]] = []

    async def fake_dispatcher(strategy_name: str, payload: Mapping[str, Any]) -> None:
        dispatcher_calls.append((strategy_name, payload))

    telemetry = DomRuntimeTelemetryService()
    strategy.set_dependencies(
        pubsub=pubsub,
        event_dispatcher=fake_dispatcher,
        runtime_telemetry=telemetry,
    )
    # Reuse the DOMSubscriptionStrategy telemetry hook so dict snapshots from the
    # Redis listener update the runtime service without requiring DomSnapshot.
    strategy._telemetry_record_snapshot = (  # type: ignore[attr-defined]
        DOMSubscriptionStrategy._telemetry_record_snapshot.__get__(
            strategy, DomStructureStrategy
        )
    )
    strategy._telemetry_start_session()
    strategy.active = True

    await strategy._run_listener()

    assert dispatcher_calls, "event dispatcher should be invoked for DOM snapshots"
    dispatched_name, dom_event = dispatcher_calls[-1]
    assert dispatched_name == strategy.name
    assert dom_event["type"] == "dom"
    assert dom_event["snapshot"]["symbol"] == "ES"

    telemetry_snapshot = telemetry.snapshot(strategy.name)
    assert telemetry_snapshot["summary"]["processed_count"] == 1
    assert telemetry_snapshot["data_push"]["symbol"] == "ES"


class FlakyDomService(DummyDomService):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    async def start_symbol(self, config: DomSymbolConfig) -> None:
        self.attempts += 1
        if self.attempts == 1:
            raise MarketDataServiceUnavailable("market data service unavailable")
        await super().start_symbol(config)


class BlockingRiskEngine:
    def evaluate_order(self, context) -> RiskDecision:
        return RiskDecision(permitted=False, reason="blocked")


class DummyOrdersClient:
    def __init__(self) -> None:
        self.submissions: list[Any] = []

    async def submit_order(self, submission: Any) -> dict[str, Any]:
        self.submissions.append(submission)
        return {}


class StaticThresholdModel:
    def __init__(self, payload: Mapping[str, float]) -> None:
        self.payload = dict(payload)
        self.calls = 0
        self.last_features: Mapping[str, float] | None = None

    def predict_thresholds(self, features: Mapping[str, float]) -> Mapping[str, float]:
        self.calls += 1
        self.last_features = dict(features)
        return dict(self.payload)


class ExplodingThresholdModel:
    def predict_thresholds(self, _features: Mapping[str, float]) -> Mapping[str, float]:
        raise RuntimeError("boom")


def test_dom_subscription_requires_pubsub_dependencies() -> None:
    strategy = DOMSubscriptionStrategy(name="dom-sub", symbol="ES")

    with pytest.raises(StrategyError) as excinfo:
        strategy.start()

    message = str(excinfo.value)
    assert "pubsub" in message
    assert strategy.active is False


def test_strategy_start_and_stop_wires_dom_service() -> None:
    asyncio.run(_run_start_and_stop())


async def _run_start_and_stop() -> None:
    service = DummyDomService()
    strategy = DomStructureStrategy(name="dom-structure", symbol="ES")
    strategy.set_dependencies(dom_service=service, event_dispatcher=_noop_dispatcher)

    assert strategy.start() is True
    await asyncio.sleep(0)
    assert len(service.listeners) == 1
    assert service.started_symbols and service.started_symbols[0].symbol == "ES"

    assert strategy.stop() is True
    await asyncio.sleep(0)
    assert service.stopped_symbols == ["ES"]
    assert not service.listeners


def test_strategy_retries_dom_subscription(caplog, monkeypatch) -> None:
    caplog.set_level("WARNING")
    asyncio.run(_run_subscription_retry(caplog, monkeypatch))


async def _run_subscription_retry(caplog, monkeypatch) -> None:
    service = FlakyDomService()
    strategy = DomStructureStrategy(name="dom-structure", symbol="ES")
    strategy.set_dependencies(dom_service=service, event_dispatcher=_noop_dispatcher)

    sleep_delays: list[float] = []
    original_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        await original_sleep(0)

    monkeypatch.setattr("src.strategies.dom.asyncio.sleep", fake_sleep)

    assert strategy.start() is True
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    for _ in range(5):
        if service.attempts >= 2:
            break
        await asyncio.sleep(0)

    assert service.attempts >= 2
    assert strategy._dom_subscription_active is True
    assert sleep_delays

    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
        and "Failed to initialise DOM subscription" in record.getMessage()
    ]
    assert warning_messages
    assert any("Retrying in" in message for message in warning_messages)

    assert strategy.stop() is True
    await asyncio.sleep(0)


def test_dom_subscription_strategy_uses_dom_service() -> None:
    asyncio.run(_run_dom_subscription_strategy_service())


async def _run_dom_subscription_strategy_service() -> None:
    service = DummyDomService()
    pubsub = DummyPubSub()

    async def dispatcher(*_args, **_kwargs) -> None:
        return None

    strategy = DOMSubscriptionStrategy(name="dom-sub", symbol="ES", depth_levels=7)
    strategy.set_dependencies(
        pubsub=pubsub,
        event_dispatcher=dispatcher,
        dom_service=service,
    )

    assert strategy.start() is True
    for _ in range(5):
        await asyncio.sleep(0)
        if service.started_symbols:
            break
    assert service.started_symbols
    config = service.started_symbols[-1]
    assert config.symbol == "ES"
    assert config.depth_levels == 7
    metadata = config.metadata or {}
    assert metadata.get("strategy") == "dom-sub"
    assert strategy._dom_subscription_active is True


def test_dom_structure_strategy_verifies_dom_subscription_health() -> None:
    asyncio.run(_run_dom_structure_subscription_health())


async def _run_dom_structure_subscription_health() -> None:
    service = DummyDomService()

    class StubCoordinator:
        def __init__(self) -> None:
            self.ensure_calls: list[tuple[str, str]] = []

        async def ensure_stream_active(self, name: str, stream: str) -> bool:
            self.ensure_calls.append((name, stream))
            return True

        async def refresh_subscription(self, name: str) -> bool:  # pragma: no cover - fallback
            return False

    coordinator = StubCoordinator()
    strategy = DomStructureStrategy(name="dom-structure", symbol="ES")
    strategy.active = True
    strategy.set_dependencies(
        dom_service=service,
        event_dispatcher=_noop_dispatcher,
        market_data_subscription_health=coordinator,
    )

    strategy.start_dom_subscription(symbol="ES", depth_levels=10)
    await strategy._dom_ensure_subscription()

    assert coordinator.ensure_calls == [("dom-structure", "dom")]
    assert strategy._dom_subscription_active is True

    assert strategy.stop() is True
    await asyncio.sleep(0)
    assert service.stopped_symbols == ["ES"]


def test_strategy_emits_signal_when_conditions_met() -> None:
    asyncio.run(_run_emits_signal())


async def _run_emits_signal() -> None:
    service = DummyDomService()
    captured_events: list[tuple[str, dict[str, Any]]] = []

    async def dispatcher(name: str, event: dict[str, Any]) -> None:
        captured_events.append((name, event))

    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        trend_threshold=0.1,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        stacking_intensity_threshold=0.0,
        ofi_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
    )
    strategy.runtime_config.name = "DOM Structure Runtime"
    strategy.set_dependencies(dom_service=service, event_dispatcher=dispatcher)

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={
            "subscription_id": "ES-DOM",
            "symbol": "ESM4",
            "sec_type": "FUT",
            "exchange": "CME",
            "currency": "USD",
        },
    )

    await service.listeners[0](snapshot)

    orders = await strategy.generate_orders()
    assert len(orders) == 1
    order = orders[0]
    assert order["side"] == OrderSide.BUY.value
    assert order["reason"] == "dom-structure"
    assert order["metadata"]["sec_type"] == "FUT"
    assert order["metadata"]["subscription_id"] == "ES-DOM"
    assert _get_metadata_value(order, "sec_type") == "FUT"
    order["metadata"]["rule_id"] = "dom-risk-rule"

    executor = StrategyOrderExecutor(DummyOrdersClient())
    submission = executor._build_submission(strategy, order)
    assert submission is not None
    assert submission.sec_type == "FUT"
    assert submission.strategy_name == "DOM Structure Runtime"
    assert submission.rule_id == "dom-risk-rule"

    assert captured_events, "expected dispatched signal event"
    _, event_payload = captured_events[0]
    assert event_payload["sec_type"] == "FUT"
    assert event_payload["currency"] == "USD"
    assert event_payload["symbol"] == "ESM4"
    assert event_payload["metadata"]["symbol"] == "ESM4"
    assert event_payload["metadata"]["sec_type"] == "FUT"


def test_fractional_default_quantity_rounds_to_integer() -> None:
    asyncio.run(_run_fractional_default_quantity())


async def _run_fractional_default_quantity() -> None:
    service = DummyDomService()
    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        trend_threshold=0.0,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        stacking_intensity_threshold=0.0,
        ofi_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
        min_signal_conditions=1,
        quantity_scale_bounds=(1.0, 1.0),
        cooldown_scale_bounds=(1.0, 1.0),
        regime_condition_overrides={
            "normal": {
                "default_quantity": 2.75,
                "required_hits": 1,
                "cooldown_seconds": 0.0,
            }
        },
    )
    strategy.set_dependencies(dom_service=service, event_dispatcher=_noop_dispatcher)

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](snapshot)

    orders = await strategy.generate_orders()
    assert len(orders) == 1
    order = orders[0]
    assert order["quantity"] == int(order["quantity"])
    assert order["quantity"] == 2
    assert order["metadata"]["order_quantity"] == order["quantity"]
    assert order["metadata"]["scaled_quantity"] == pytest.approx(2.75)


def test_strategy_respects_risk_engine_blocks() -> None:
    asyncio.run(_run_respects_risk_block())


async def _run_respects_risk_block() -> None:
    service = DummyDomService()
    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        trend_threshold=0.1,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        stacking_intensity_threshold=0.0,
        ofi_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
    )
    strategy.set_dependencies(
        dom_service=service,
        risk_engine=BlockingRiskEngine(),
        event_dispatcher=_noop_dispatcher,
    )

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](snapshot)

    orders = await strategy.generate_orders()
    assert orders == []


def test_threshold_model_predictions_merge() -> None:
    asyncio.run(_run_threshold_model_predictions_merge())


async def _run_threshold_model_predictions_merge() -> None:
    service = DummyDomService()
    model = StaticThresholdModel({"ofi_threshold": 9.0, "volatility_scale": 1.2})
    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        threshold_model_enabled=True,
        threshold_model_refresh_seconds=0.0,
        ofi_threshold=0.0,
        stacking_intensity_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        min_signal_conditions=1,
    )
    strategy.set_dependencies(
        dom_service=service,
        event_dispatcher=_noop_dispatcher,
        threshold_model_client=model,
    )

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](snapshot)

    await strategy.generate_orders()
    detail = strategy._latest_adaptive_thresholds.get("ofi_threshold")
    assert detail is not None
    assert detail.get("model_applied") is True
    assert detail.get("model_value") == pytest.approx(9.0)
    vol_detail = strategy._latest_adaptive_thresholds.get("volatility_scale")
    assert vol_detail is not None
    assert vol_detail.get("model_applied") is True
    assert vol_detail.get("smoothed") == pytest.approx(1.2)
    assert model.calls >= 1
    assert model.last_features is not None
    assert "volatility_scale" in model.last_features

    assert strategy.stop() is True


def test_threshold_model_failure_falls_back(caplog) -> None:
    asyncio.run(_run_threshold_model_failure(caplog))


async def _run_threshold_model_failure(caplog) -> None:
    caplog.set_level("INFO")
    service = DummyDomService()
    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        threshold_model_enabled=True,
        threshold_model_refresh_seconds=0.0,
        ofi_threshold=0.0,
        stacking_intensity_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        min_signal_conditions=1,
    )
    strategy.set_dependencies(
        dom_service=service,
        event_dispatcher=_noop_dispatcher,
        threshold_model_client=ExplodingThresholdModel(),
    )

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](snapshot)
    await strategy.generate_orders()
    detail = strategy._latest_adaptive_thresholds.get("ofi_threshold")
    assert detail is not None
    assert detail.get("model_applied", False) is False
    error_messages = [
        record.getMessage()
        for record in caplog.records
        if "Threshold model" in record.getMessage()
    ]
    assert error_messages
    assert not strategy._latest_model_thresholds

    assert strategy.stop() is True


def test_strategy_cooldown_prevents_duplicate_signals() -> None:
    asyncio.run(_run_cooldown_prevents_duplicates())


async def _run_cooldown_prevents_duplicates() -> None:
    service = DummyDomService()
    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        trend_threshold=0.1,
        cooldown_seconds=5.0,
        signal_frequency_seconds=0.0,
        stacking_intensity_threshold=0.0,
        ofi_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
    )
    strategy.set_dependencies(dom_service=service, event_dispatcher=_noop_dispatcher)

    assert strategy.start() is True
    await asyncio.sleep(0)

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](snapshot)
    await strategy.generate_orders()

    second_snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("12")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("3")),),
        received_at=datetime.now(timezone.utc),
        metadata={},
    )

    await service.listeners[0](second_snapshot)
    orders = await strategy.generate_orders()
    assert orders == []


def test_adaptive_override_and_reset_preserve_signal_flow() -> None:
    asyncio.run(_run_adaptive_override_and_reset())


async def _run_adaptive_override_and_reset() -> None:
    service = DummyDomService()
    captured_events: list[tuple[str, dict[str, Any]]] = []

    async def dispatcher(name: str, event: dict[str, Any]) -> None:
        captured_events.append((name, event))

    strategy = DomStructureStrategy(
        name="dom-structure",
        symbol="ES",
        trend_threshold=0.1,
        cooldown_seconds=0.0,
        signal_frequency_seconds=0.0,
        stacking_intensity_threshold=0.0,
        ofi_threshold=0.0,
        obi_long_threshold=0.0,
        obi_short_threshold=1.0,
        fake_breakout_max=None,
        momentum_tick_threshold=0.0,
    )
    strategy.set_dependencies(dom_service=service, event_dispatcher=dispatcher)

    assert strategy.start() is True
    await asyncio.sleep(0)
    strategy.min_processing_interval = 0.0

    override_result = strategy.apply_parameter_updates(
        {"adaptive_threshold_override": {"ofi_threshold": 0.0}}
    )
    assert "adaptive_threshold_override" in override_result

    snapshot = DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("4000.00"), size=Decimal("10")),),
        asks=(DomLevel(price=Decimal("4000.25"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
        metadata={"subscription_id": "ES-DOM"},
    )

    await service.listeners[0](snapshot)

    orders = await strategy.generate_orders()
    assert len(orders) == 1
    order_metadata = orders[0]["metadata"]
    assert "adaptive_debug" in order_metadata
    ofi_debug = order_metadata["adaptive_debug"].get("ofi_threshold")
    assert ofi_debug is not None
    assert "raw" in ofi_debug and "smoothed" in ofi_debug and "quantile" in ofi_debug

    reset_result = strategy.apply_parameter_updates({"reset_adaptive_state": True})
    assert reset_result.get("reset_adaptive_state") is True
    assert not strategy._adaptive_threshold_overrides
    assert len(strategy._adaptive_threshold._differences) == 0

    await service.listeners[0](snapshot)
    reset_orders = await strategy.generate_orders()
    assert reset_orders, "expected orders after adaptive reset"
    reset_metadata = reset_orders[0]["metadata"]
    assert "adaptive_debug" in reset_metadata
    assert captured_events, "expected dispatched events"
    _, event_payload = captured_events[0]
    assert "adaptive_debug" in event_payload["metadata"]


def test_record_trade_result_trips_breaker() -> None:
    strategy = DomStructureStrategy(name="dom-structure", symbol="ES")
    strategy.record_trade_result(-1.0)
    strategy.record_trade_result(-1.0)
    strategy.record_trade_result(-1.0)
    assert strategy.breaker_tripped is True
    strategy.record_trade_result(5.0)
    assert strategy.breaker_tripped is False
