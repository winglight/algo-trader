import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import MethodType, SimpleNamespace

import pytest

from src.strategy.base import StrategyManager
from src.strategy.runner import StrategyRunner
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.dom import DOMSubscriptionStrategy
from src.strategies.templates import DomStructureStrategy
from src.dom.service import DomSnapshot, DomLevel, DomSymbolConfig
from src.server.market_data import MarketDataServiceUnavailable


class _FakeStream:
    def __init__(self, messages):
        self._messages = list(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


class _FakePubSub:
    def __init__(self, messages):
        self._messages = messages
        self.listened_channels = []

    async def listen(self, channel):
        self.listened_channels.append(channel)
        return _FakeStream(self._messages)


def test_dom_subscription_strategy_records_dom_snapshots():
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))
    message_time = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    messages = [
        {
            "symbol": "ES",
            "subscription_id": "ES",
            "timestamp": message_time,
            "bids": [{"size": 10}],
            "asks": [{"size": 5}],
        }
    ]
    pubsub = _FakePubSub(messages)
    captured_events = []

    def event_dispatcher(name, payload):
        captured_events.append((name, payload))

    async def scenario():
        strategy = DOMSubscriptionStrategy(name="TestDOM", symbol="ES")
        strategy.identifier = 101
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=event_dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        snapshot = telemetry.snapshot(101)
        assert snapshot["summary"]["processed_count"] == 1
        assert snapshot["summary"]["is_receiving_data"] is True
        assert captured_events
        assert pubsub.listened_channels == ["market.dom-ES"]

        assert strategy.stop() is True
        stopped_snapshot = telemetry.snapshot(101)
        assert stopped_snapshot["summary"]["is_receiving_data"] is False

    asyncio.run(scenario())


def test_dom_subscription_strategy_accepts_service_assigned_identifier() -> None:
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))
    message_time = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    messages = [
        {
            "symbol": "ES",
            "subscription_id": "srv-es-001",
            "timestamp": message_time,
            "bids": [{"size": 3}],
            "asks": [{"size": 4}],
        }
    ]
    pubsub = _FakePubSub(messages)
    captured_events: list[tuple[str, dict[str, object]]] = []

    def event_dispatcher(name, payload):
        captured_events.append((name, payload))

    async def scenario() -> None:
        strategy = DOMSubscriptionStrategy(name="TestDOM", symbol="ES")
        strategy.identifier = 303
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=event_dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        snapshot = telemetry.snapshot(303)
        assert snapshot["summary"]["processed_count"] == 1
        assert snapshot["summary"]["is_receiving_data"] is True
        assert captured_events
        assert pubsub.listened_channels == ["market.dom-ES"]
        assert strategy._service_subscription_id == "srv-es-001"

        assert strategy.stop() is True

    asyncio.run(scenario())


def test_dom_subscription_strategy_refreshes_subscription_id_on_symbol_change() -> None:
    strategy = DOMSubscriptionStrategy(name="TestDOM", symbol="ES")

    assert strategy.subscription_id == "ES"
    applied = strategy.apply_parameter_updates({"symbol": "nq"})

    assert applied["symbol"] == "NQ"
    assert applied["subscription_id"] == "NQ"
    assert strategy.subscription_id == "NQ"
    assert strategy._resolve_channel("market.dom") == "market.dom-NQ"
    assert strategy._accept_snapshot({"symbol": "NQ"}) is True
    assert strategy._accept_snapshot({"symbol": "ES"}) is False
def test_dom_structure_strategy_emits_telemetry(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 202
        captured_events: list[tuple[str, dict[str, object]]] = []

        async def event_dispatcher(name, payload):
            captured_events.append((name, payload))

        strategy.set_dependencies(
            dom_service=dom_service,
            runtime_telemetry=telemetry,
            event_dispatcher=event_dispatcher,
        )

        assert strategy.start() is True

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (True, None)  # type: ignore[attr-defined]

        snapshot = DomSnapshot(
            symbol="ES",
            bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
            asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
            received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            metadata={"subscription_id": "ES"},
        )

        strategy.active = True
        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await strategy._on_dom_snapshot(snapshot)

        telemetry_snapshot = telemetry.snapshot(202)
        assert telemetry_snapshot["summary"]["processed_count"] == 1
        assert telemetry_snapshot["summary"]["threshold_hits"] == 1
        assert telemetry_snapshot["summary"]["buy_signals"] == 1

        logs = telemetry_snapshot["logs"]
        assert any(entry["message"] == "Signal generated" for entry in logs)
        assert captured_events
        dispatch_name, payload = captured_events[0]
        assert dispatch_name == "Struct"
        assert payload["type"] == "dom_structure_signal"
        assert payload["side"] == "BUY"
        assert payload["reason"] == "dom-structure"
        assert payload["symbol"] == "ES"
        assert "timestamp" in payload

        assert strategy.stop() is True

        asyncio.run(scenario())


@pytest.mark.asyncio
async def test_dom_subscription_retry_logs_market_data_issue(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FailingDomService:
        async def start(self) -> None:
            return None

        def is_running(self) -> bool:
            return True

        async def start_symbol(self, config: DomSymbolConfig) -> None:
            raise MarketDataServiceUnavailable("market data unavailable")

    strategy = DOMSubscriptionStrategy(name="Retry", symbol="ES")
    strategy.identifier = 404
    strategy.set_dependencies(runtime_telemetry=telemetry, dom_service=_FailingDomService())
    strategy._telemetry_start_session()
    strategy._dom_subscription_symbol = "ES"
    strategy._dom_subscription_depth_levels = 10
    strategy.active = True

    submitted: list[bool] = []

    def _capture_submit(coro: object) -> None:
        submitted.append(True)
        try:
            coro.close()  # type: ignore[attr-defined]
        except AttributeError:
            pass

    async def _immediate_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(strategy, "_dom_submit_async", _capture_submit)
    monkeypatch.setattr("src.strategies.dom.asyncio.sleep", _immediate_sleep)

    await strategy._dom_ensure_subscription()

    session = telemetry._sessions[strategy.identifier]
    last_log = session.iter_logs()[-1]
    assert last_log.details["cause_code"] == "market_data/unavailable"
    assert last_log.details["cause_category"] == "market_data"
    assert session.status_cause_code == "warning"
    assert strategy._dom_subscription_retry_attempts == 1
    assert submitted == [True]


@pytest.mark.asyncio
async def test_dom_subscription_success_clears_status(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FlakyDomService:
        def __init__(self) -> None:
            self.fail = True

        async def start(self) -> None:
            return None

        def is_running(self) -> bool:
            return True

        async def start_symbol(self, config: DomSymbolConfig) -> None:
            if self.fail:
                self.fail = False
                raise MarketDataServiceUnavailable("market data unavailable")

    service = _FlakyDomService()
    strategy = DOMSubscriptionStrategy(name="Recover", symbol="ES")
    strategy.identifier = 405
    strategy.set_dependencies(runtime_telemetry=telemetry, dom_service=service)
    strategy._telemetry_start_session()
    strategy._dom_subscription_symbol = "ES"
    strategy._dom_subscription_depth_levels = 10
    strategy.active = True

    def _discard(coro: object) -> None:
        try:
            coro.close()  # type: ignore[attr-defined]
        except AttributeError:
            pass

    monkeypatch.setattr(strategy, "_dom_submit_async", _discard)

    async def _immediate_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("src.strategies.dom.asyncio.sleep", _immediate_sleep)

    await strategy._dom_ensure_subscription()
    session = telemetry._sessions[strategy.identifier]
    assert session.status_cause_code == "warning"

    await strategy._dom_ensure_subscription()
    success_log = session.iter_logs()[-1]
    assert success_log.details["cause_code"] == "dom/subscription_established"
    assert success_log.details["attempt"] == 1
    assert session.status_cause_code is None
    assert strategy._dom_subscription_retry_attempts == 0


@pytest.mark.asyncio
async def test_dom_structure_stream_health_warning_excludes_regime():
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))
    strategy = DomStructureStrategy(name="Struct", symbol="ES")
    strategy.identifier = 606
    strategy.set_dependencies(runtime_telemetry=telemetry)

    class _Facade:
        async def ensure_stream_active(self, name: str, kind: str) -> bool:
            return False

        async def refresh_subscription(self, name: str) -> bool:
            return False

    facade = _Facade()
    strategy._market_data_subscription_health = facade
    strategy.active = True
    strategy._telemetry_start_session()

    await strategy._verify_dom_stream_health()

    snapshot = telemetry.snapshot(strategy.identifier)
    warning_entry = next(
        entry
        for entry in snapshot["logs"]
        if entry["message"] == "DOM subscription inactive; awaiting coordinator refresh"
    )
    details = warning_entry.get("details", {}) or {}
    assert "regime" not in details
    assert "regime_settings" not in details
def test_dom_structure_strategy_logs_risk_reason(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 404
        captured_events: list[tuple[str, dict[str, object]]] = []

        async def event_dispatcher(name, payload):
            captured_events.append((name, payload))

        strategy.set_dependencies(
            dom_service=dom_service,
            runtime_telemetry=telemetry,
            event_dispatcher=event_dispatcher,
        )

        assert strategy.start() is True

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (False, "Position limit reached")  # type: ignore[attr-defined]

        snapshot = DomSnapshot(
            symbol="ES",
            bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
            asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
            received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            metadata={"subscription_id": "ES"},
        )

        strategy.active = True
        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await strategy._on_dom_snapshot(snapshot)

        telemetry_snapshot = telemetry.snapshot(404)
        blocked_logs = [
            entry
            for entry in telemetry_snapshot["logs"]
            if entry["message"].startswith("Signal blocked by risk controls")
        ]
        assert blocked_logs
        blocked_entry = blocked_logs[-1]
        assert blocked_entry["message"].endswith("Position limit reached")
        details = blocked_entry.get("details") or {}
        assert details.get("risk_reason") == "Position limit reached"
        assert not captured_events

        assert strategy.stop() is True

    asyncio.run(scenario())


def test_dom_subscription_strategy_requests_refresh_when_stream_missing():
    async def scenario() -> None:
        telemetry = DomRuntimeTelemetryService(
            clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
        )

        class _DummyDomService:
            def __init__(self) -> None:
                self.configs: list[DomSymbolConfig] = []

            async def start(self) -> None:
                return None

            def is_running(self) -> bool:
                return True

            async def start_symbol(self, config: DomSymbolConfig) -> None:
                self.configs.append(config)

        dom_service = _DummyDomService()
        refresh_calls: list[str] = []
        ensure_results = [False, True]

        async def ensure_stream_active(strategy_id: str, stream: str) -> bool:
            assert stream == "dom"
            return ensure_results.pop(0) if ensure_results else True

        async def refresh_subscription(strategy_id: str) -> bool:
            refresh_calls.append(strategy_id)
            return True

        facade = SimpleNamespace(
            ensure_stream_active=ensure_stream_active,
            refresh_subscription=refresh_subscription,
        )

        strategy = DOMSubscriptionStrategy(name="TestDOM", symbol="ES")
        strategy.identifier = 404
        strategy.set_dependencies(
            dom_service=dom_service,
            runtime_telemetry=telemetry,
            market_data_subscription_health=facade,
        )
        strategy._telemetry_start_session()
        strategy.active = True
        strategy._dom_subscription_symbol = "ES"
        strategy._dom_subscription_depth_levels = 10

        await strategy._dom_ensure_subscription()

        assert refresh_calls == ["TestDOM"]
        snapshot = telemetry.snapshot(strategy.identifier)
        logs = [entry["message"] for entry in snapshot["logs"]]
        assert any("DOM subscription inactive" in message for message in logs)
        summary = snapshot["summary"]
        assert summary["is_receiving_data"] is False
        assert summary["awaiting_data"] is True

        telemetry.record_dom_snapshot(strategy.identifier)
        await strategy._verify_dom_stream_health()

        assert refresh_calls == ["TestDOM"]
        recovery_snapshot = telemetry.snapshot(strategy.identifier)
        recovery_logs = [entry["message"] for entry in recovery_snapshot["logs"]]
        assert any("DOM subscription restored" in message for message in recovery_logs)
        recovery_summary = recovery_snapshot["summary"]
        assert recovery_summary["is_receiving_data"] is True
        assert recovery_summary["awaiting_data"] is False

    asyncio.run(scenario())


def test_dom_structure_strategy_dispatches_runner_orders(monkeypatch):
    telemetry = DomRuntimeTelemetryService(clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc))

    class _FakeDomService:
        def __init__(self):
            self._listener = None

        def register_listener(self, callback):
            self._listener = callback
            return lambda: None

        async def start(self):
            return None

        async def start_symbol(self, config):
            return None

        async def stop_symbol(self, symbol):
            return None

        def is_running(self):
            return True

    async def scenario():
        dom_service = _FakeDomService()
        strategy = DomStructureStrategy(name="Struct", symbol="ES")
        strategy.identifier = 303
        strategy.set_dependencies(dom_service=dom_service, runtime_telemetry=telemetry)

        manager = StrategyManager()
        manager.register(strategy)

        captured_events: list[tuple[str, dict[str, object]]] = []
        captured_orders: list[tuple[str, list[dict[str, object]]]] = []

        async def order_handler(active_strategy, orders):
            captured_orders.append((active_strategy.name, list(orders)))

        runner = StrategyRunner(manager, order_handler=order_handler)

        async def dispatch(name, payload):
            captured_events.append((name, payload))
            await runner.dispatch_market_event(name, payload)

        manager.set_shared_dependencies(event_dispatcher=dispatch)

        strategy.min_processing_interval = 0.0
        strategy.min_signal_conditions = 1
        strategy.cooldown_seconds = 0.0
        strategy.signal_frequency_seconds = 0.0
        strategy.default_quantity = 1.0
        strategy.breaker_tripped = False

        strategy._extract_mid_price = lambda snapshot: 100.0  # type: ignore[attr-defined]
        strategy._compute_imbalance = lambda snapshot: (1.0, 1.0, 0.0)  # type: ignore[attr-defined]
        strategy._compute_spread = lambda snapshot: 0.25  # type: ignore[attr-defined]
        strategy._update_structure = lambda timestamp, mid_price: None  # type: ignore[attr-defined]
        strategy._structure_extremes = lambda: (99.0, 101.0)  # type: ignore[attr-defined]
        strategy._detect_zone = lambda mid_price, support, resistance: "support"  # type: ignore[attr-defined]
        strategy._trend_score = lambda imbalance, total_bid, total_ask: 1.0  # type: ignore[attr-defined]
        strategy._compute_momentum = lambda mid_price: 0.5  # type: ignore[attr-defined]
        strategy._evaluate_conditions = lambda **kwargs: [True]  # type: ignore[attr-defined]
        strategy._resolve_side = lambda zone, imbalance: "BUY"  # type: ignore[attr-defined]
        strategy._passes_risk = lambda side, quantity: (True, None)  # type: ignore[attr-defined]

        monkeypatch.setattr(time, "monotonic", lambda: 100.0)

        await runner.start_strategy("Struct", ignore_schedule=True)

        try:
            snapshot = DomSnapshot(
                symbol="ES",
                bids=(DomLevel(price=Decimal("100"), size=Decimal("10")),),
                asks=(DomLevel(price=Decimal("100.5"), size=Decimal("8")),),
                received_at=datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
                metadata={"subscription_id": "ES"},
            )

            assert dom_service._listener is not None
            await dom_service._listener(snapshot)

            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert captured_events
            assert captured_orders
            assert captured_orders[0][0] == "Struct"
            assert captured_orders[0][1][0]["side"] == "BUY"
            assert captured_orders[0][1][0]["reason"] == "dom-structure"
        finally:
            await runner.stop_strategy("Struct")
            await runner.shutdown()

    asyncio.run(scenario())
