import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal

from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.dom import DOMSubscriptionStrategy
from src.strategies.templates import DomStructureStrategy
from src.dom.service import DomSnapshot, DomLevel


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
        strategy.set_dependencies(
            pubsub=pubsub,
            event_dispatcher=event_dispatcher,
            runtime_telemetry=telemetry,
        )

        assert strategy.start() is True
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        snapshot = telemetry.snapshot("TestDOM")
        assert snapshot["summary"]["processed_count"] == 1
        assert snapshot["summary"]["is_receiving_data"] is True
        assert captured_events
        assert pubsub.listened_channels == ["market.dom"]

        assert strategy.stop() is True
        stopped_snapshot = telemetry.snapshot("TestDOM")
        assert stopped_snapshot["summary"]["is_receiving_data"] is False

    asyncio.run(scenario())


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
        strategy.set_dependencies(dom_service=dom_service, runtime_telemetry=telemetry)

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
        strategy._passes_risk = lambda side, quantity: True  # type: ignore[attr-defined]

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

        telemetry_snapshot = telemetry.snapshot("Struct")
        assert telemetry_snapshot["summary"]["processed_count"] == 1
        assert telemetry_snapshot["summary"]["threshold_hits"] == 1
        assert telemetry_snapshot["summary"]["buy_signals"] == 1

        logs = telemetry_snapshot["logs"]
        assert any(entry["message"] == "Signal generated" for entry in logs)

        assert strategy.stop() is True

    asyncio.run(scenario())
