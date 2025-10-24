from __future__ import annotations

from datetime import datetime, time

import pytest

from src.data_layer import reset_data_source_manager, set_data_source_manager
from src.strategy import (
    BaseStrategy,
    StrategyError,
    StrategyManager,
    StrategyRegistrationError,
    StrategyRuntimeConfig,
    StrategySchedule,
    TimeWindow,
)
from src.strategies.candle import CandleSubscriptionStrategy


class DummyStrategy(BaseStrategy):
    def __init__(self, name: str, *, runtime_config: StrategyRuntimeConfig | None = None) -> None:
        super().__init__(name=name, runtime_config=runtime_config)
        self.events: list[str] = []

    def start(self) -> bool:
        started = super().start()
        if started:
            self.events.append("started")
        return started

    def stop(self) -> bool:
        stopped = super().stop()
        if stopped:
            self.events.append("stopped")
        return stopped


class FailingStartStrategy(DummyStrategy):
    def start(self) -> bool:  # pragma: no cover - behaviour under test
        raise StrategyError("boom")


def make_manager(now: datetime) -> StrategyManager:
    return StrategyManager(clock=lambda: now)


def test_register_and_list_descriptions() -> None:
    strategy = DummyStrategy("demo")
    manager = make_manager(datetime(2024, 4, 15, 9, 0))

    manager.register(strategy)

    [description] = manager.list_descriptions()
    assert description["name"] == "demo"
    assert description["enabled"] is True
    assert description["active"] is False
    assert description["windows"] == [
        {"start": "00:00:00", "end": "23:59:59"}
    ]


def test_register_duplicate_strategy_raises() -> None:
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(DummyStrategy("demo"))

    with pytest.raises(StrategyRegistrationError):
        manager.register(DummyStrategy("demo"))


def test_start_respects_schedule_and_can_force_start() -> None:
    schedule = StrategySchedule(
        windows=[TimeWindow(time(9, 0), time(10, 0))],
        skip_weekends=False,
    )
    config = StrategyRuntimeConfig(name="demo", schedule=schedule)
    strategy = DummyStrategy("demo", runtime_config=config)
    manager = StrategyManager(clock=lambda: datetime(2024, 4, 15, 8, 0))
    manager.register(strategy)

    with pytest.raises(StrategyError) as excinfo:
        manager.start("demo")
    assert "outside configured schedule" in str(excinfo.value)
    assert strategy.active is False

    assert manager.start("demo", ignore_schedule=True) is True
    assert strategy.active is True


def test_start_requires_configured_symbol() -> None:
    strategy = DummyStrategy("demo")
    strategy.symbol = ""  # type: ignore[attr-defined]
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)

    with pytest.raises(StrategyError) as excinfo:
        manager.start("demo", ignore_schedule=True)

    message = str(excinfo.value)
    assert "symbol is not configured" in message
    assert strategy.active is False


def test_synchronize_starts_and_stops_by_schedule() -> None:
    strategy = DummyStrategy("demo")
    strategy.runtime_config.update_schedule(
        windows=[(time(9, 0), time(10, 0))],
        skip_weekends=False,
    )
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)

    actions = manager.synchronize()
    assert actions == {"demo": "started"}
    assert strategy.active is True

    later = datetime(2024, 4, 15, 23, 30)
    actions = manager.synchronize(moment=later)
    assert actions == {"demo": "stopped"}
    assert strategy.active is False


def test_synchronize_handles_start_errors_gracefully(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING")
    strategy = FailingStartStrategy("demo")
    strategy.runtime_config.update_schedule(
        windows=[(time(9, 0), time(10, 0))],
        skip_weekends=False,
    )
    manager = make_manager(datetime(2024, 4, 15, 9, 30))
    manager.register(strategy)

    actions = manager.synchronize()

    assert actions == {}
    assert strategy.active is False
    assert any(
        "Failed to start 'demo' during synchronize" in message for message in caplog.messages
    )


def test_disable_stops_running_strategy() -> None:
    strategy = DummyStrategy("demo")
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)
    manager.start("demo")

    manager.disable("demo")
    assert strategy.enabled is False
    assert strategy.active is False
    assert "stopped" in strategy.events


def test_apply_parameters_validates_definitions() -> None:
    strategy = DummyStrategy("demo")
    strategy.set_parameter_definitions(
        {
            "threshold": {"type": "float", "min": 0.0, "max": 10.0, "default": 1.0},
            "enabled": {"type": "bool"},
        }
    )

    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)

    applied = manager.apply_parameters("demo", {"threshold": "2.5", "enabled": "true"})
    assert applied == {"threshold": 2.5, "enabled": True}

    with pytest.raises(StrategyError):
        manager.apply_parameters("demo", {"threshold": 20})


def test_set_shared_dependencies_updates_existing_strategies() -> None:
    strategy = DummyStrategy("demo")
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)

    manager.set_shared_dependencies(order_manager="orders")
    assert strategy.order_manager == "orders"

    manager.set_shared_dependencies(order_manager="orders2", queue_manager="queue")
    assert strategy.order_manager == "orders2"
    assert strategy.queue_manager == "queue"


def test_unregister_removes_strategy_and_stops_if_active() -> None:
    strategy = DummyStrategy("demo")
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)
    manager.start("demo", ignore_schedule=True)

    manager.unregister("demo")
    assert strategy.strategy_manager is None
    assert strategy.active is False

    with pytest.raises(StrategyRegistrationError):
        manager.get("demo")


def test_set_shared_dependencies_injects_global_data_layer_manager() -> None:
    strategy = CandleSubscriptionStrategy(name="candle", symbol="BTCUSD")
    manager = make_manager(datetime(2024, 4, 15, 9, 0))
    manager.register(strategy)

    assert strategy._data_layer_manager is None  # type: ignore[attr-defined]

    try:
        marker = object()
        set_data_source_manager(marker)  # globally configure the singleton

        # This fallback exists for runners that bypass StrategyServiceResources
        manager.set_shared_dependencies()
    finally:
        reset_data_source_manager()

    assert strategy._data_layer_manager is marker  # type: ignore[attr-defined]
