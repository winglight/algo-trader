import asyncio
from datetime import datetime, timezone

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
    assert order["metadata"]["sec_type"] == "FUT"
    assert order["metadata"]["symbol"] == "ESM4"

    snapshot = telemetry.snapshot(strategy_id)
    assert snapshot["summary"]["threshold_hits"] == 1
    assert snapshot["summary"]["buy_signals"] == 1
    log_entry = next(
        (entry for entry in snapshot["logs"] if entry["message"] == "Momentum signal generated"),
        None,
    )
    assert log_entry is not None
    assert log_entry["details"]["imbalance"] == 250.0
    assert log_entry["details"]["bid_volume"] == 300.0
    assert log_entry["details"]["ask_volume"] == 50.0
    assert log_entry["details"]["symbol"] == "ESM4"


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
        entry for entry in snapshot["logs"] if entry["message"] == "Momentum signal generated"
    ]
    assert len(momentum_logs) == 2


def test_mean_reversion_strategy_generates_orders():
    telemetry = StubTelemetryService()
    strategy = MeanReversionStrategy(name="mean-test")
    strategy.set_dependencies(runtime_telemetry=telemetry)

    async def scenario():
        for price in range(100, 140):
            await strategy.on_market_event({"price": float(price)})
        await strategy.on_market_event({"price": 160.0})
        first = await strategy.generate_orders()
        await strategy.on_market_event({"price": 120.0})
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
