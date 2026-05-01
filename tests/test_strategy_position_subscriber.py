import asyncio
import contextlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sys
import types

_cfg_mod = types.ModuleType("src.strategy_service.config")
setattr(_cfg_mod, "StrategyServiceSettings", type("StrategyServiceSettings", (), {}))
sys.modules.setdefault("src.strategy_service.config", _cfg_mod)
_runner_mod = types.ModuleType("src.strategy_service.live_strategy_runner")
setattr(_runner_mod, "PredictiveLiveStrategyRunner", type("PredictiveLiveStrategyRunner", (), {}))
sys.modules.setdefault("src.strategy_service.live_strategy_runner", _runner_mod)
_mon_mod = types.ModuleType("src.strategy_service.monitoring")
setattr(_mon_mod, "StrategyServiceMonitor", type("StrategyServiceMonitor", (), {}))
sys.modules.setdefault("src.strategy_service.monitoring", _mon_mod)

from src.strategy.base import StrategyRegistrationError
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import (
    StrategyServiceResources,
    _extract_account_snapshot_quantities,
)
from src.server.account import AccountServiceResponseError


class _DummySubscriber:
    def __init__(self):
        self.starts: list[str] = []
        self._listener_task: asyncio.Task | None = None

    async def start(self, channel: str) -> None:
        self.starts.append(channel)
        self._listener_task = asyncio.create_task(asyncio.sleep(10))

    async def stop(self) -> None:
        self._listener_task = None


class _FakeListener:
    def __init__(self, messages):
        self._iter = iter(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


class _FakePubSub:
    def __init__(self, messages):
        self._messages = messages

    async def listen(self, channel: str):
        return _FakeListener(self._messages)


class _DummyRiskManager:
    def __init__(self):
        self._configs = {1: object()}
        self.resume_strategy = AsyncMock()
        self.suspend_strategy = AsyncMock()
        self.record_execution = AsyncMock()
        self._stop_handler = None

    def set_stop_handler(self, handler) -> None:
        self._stop_handler = handler


class _RuntimeConfig:
    def __init__(self, primary_symbol: str):
        self.primary_symbol = primary_symbol
        self.schedule = SimpleNamespace(timezone="UTC")

    def is_available(self) -> bool:
        return True


class _DummyStrategy:
    def __init__(self, name: str, identifier: str, primary_symbol: str):
        self.name = name
        self.identifier = identifier
        self.active = True
        self.runtime_config = _RuntimeConfig(primary_symbol)
        self.avg_entry_price = None
        self.entry_price = None


class _DummyManager:
    def __init__(self, strategy: _DummyStrategy):
        self._strategy = strategy
        self.calls: list[str] = []
        self.last_returned: dict[str, _DummyStrategy] = {}

    def iter_strategies(self):
        return [self._strategy]

    def get(self, identifier: str):
        self.calls.append(identifier)
        if identifier in (self._strategy.name, self._strategy.identifier):
            self.last_returned[identifier] = self._strategy
            return self._strategy
        raise StrategyRegistrationError("not found")


class _RetryingAccountClient:
    def __init__(self) -> None:
        self.subscribe_attempts = 0

    async def is_ready(self) -> bool:
        return True

    async def subscribe(self):
        self.subscribe_attempts += 1
        if self.subscribe_attempts < 3:
            raise AccountServiceResponseError(500, "Internal Server Error")
        return SimpleNamespace(status="subscribed", subscriptions=1)


@pytest.mark.asyncio
async def test_start_position_subscriber_without_symbol_mapping_starts_listener():
    resources = StrategyServiceResources()
    resources._settings = SimpleNamespace(
        account_positions_channel="positions",
        redis_positions_channel=None,
        account_channel_prefix="demo:",
        market_timezone="UTC",
    )
    resources.position_subscriber = _DummySubscriber()

    await resources.start_position_subscriber()

    assert resources._position_subscriber_channel == "demo:positions"
    assert resources._position_subscriber_started_at is not None
    assert resources.position_subscriber.starts == ["demo:positions"]

    await resources.start_position_subscriber()

    assert resources.position_subscriber.starts == ["demo:positions"]
    task = resources.position_subscriber._listener_task
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_position_events_update_risk_and_exit():
    strategy = _DummyStrategy("demo-strategy", "s-1", "ES")
    resources = StrategyServiceResources()
    resources._settings = SimpleNamespace(
        account_positions_channel="positions",
        redis_positions_channel=None,
        account_channel_prefix="",
        market_timezone="UTC",
    )
    resources.manager = _DummyManager(strategy)
    resources.pubsub_channel = _FakePubSub(
        [
            {
                "positions": [
                    {
                        "symbol": "ES",
                        "position": 2,
                        "unrealized_pnl": -15.5,
                        "avg_cost": 4300.0,
                        "mark_price": 4295.0,
                        "loss_duration": 5,
                        "loss_started_at": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            }
        ]
    )
    resources.risk_manager = _DummyRiskManager()
    resources._strategies_by_symbol = {"ES": {1}}

    config = StrategyConfigModel(
        id=1,
        strategy_type="demo",
        title=strategy.name,
        description=None,
        enabled=True,
        parameters={"exit_config": {"take_profit": 1.5}},
        primary_symbol="ES",
    )
    resources._strategy_configs[strategy.name] = config
    resources._index_strategy_config(config)
    resources._record_strategy_identity(strategy.name, config.id)

    resources.position_subscriber = resources._create_position_subscriber()

    await resources.start_position_subscriber()
    await asyncio.wait_for(resources.position_subscriber._listener_task, timeout=1)

    assert resources.risk_manager.record_execution.await_count == 1
    assert resources.risk_manager.record_execution.await_args.kwargs["net_position"] == 2
    assert resources.risk_manager.record_execution.await_args.kwargs["unrealized_pnl"] == -15.5
    assert strategy.avg_entry_price == 4300.0
    assert resources._position_subscriber_last_message_at is not None


@pytest.mark.asyncio
async def test_zero_position_does_not_release_active_strategy_subscription():
    strategy = _DummyStrategy("demo-strategy", "s-1", "ES")
    resources = StrategyServiceResources()
    resources._settings = SimpleNamespace(
        account_positions_channel="positions",
        redis_positions_channel=None,
        account_channel_prefix="",
        market_timezone="UTC",
    )
    resources.manager = _DummyManager(strategy)
    resources.pubsub_channel = _FakePubSub(
        [
            {
                "positions": [
                    {
                        "symbol": "ES",
                        "position": 0,
                    }
                ]
            }
        ]
    )
    resources.risk_manager = _DummyRiskManager()
    resources._strategies_by_symbol = {"ES": {1}}
    resources.subscription_coordinator = SimpleNamespace(release=AsyncMock())

    config = StrategyConfigModel(
        id=1,
        strategy_type="demo",
        title=strategy.name,
        description=None,
        enabled=True,
        parameters={},
        primary_symbol="ES",
    )
    resources._strategy_configs[strategy.name] = config
    resources._index_strategy_config(config)
    resources._record_strategy_identity(strategy.name, config.id)

    resources.position_subscriber = resources._create_position_subscriber()
    await resources.start_position_subscriber()
    await asyncio.wait_for(resources.position_subscriber._listener_task, timeout=1)

    resources.subscription_coordinator.release.assert_not_awaited()


def test_extract_account_snapshot_quantities_prefers_signed_position_over_quantity() -> None:
    payload = {
        "positions": [
            {
                "symbol": "MNQ",
                "quantity": 1,
                "position": -1,
                "position_side": "SHORT",
            }
        ]
    }

    quantities = _extract_account_snapshot_quantities(payload)

    assert quantities["MNQ"] == -1.0


def test_extract_account_snapshot_quantities_applies_short_side_to_unsigned_quantity() -> None:
    payload = {
        "positions": [
            {
                "symbol": "MNQ",
                "quantity": 1,
                "position_side": "SHORT",
            }
        ]
    }

    quantities = _extract_account_snapshot_quantities(payload)

    assert quantities["MNQ"] == -1.0


@pytest.mark.asyncio
async def test_zero_position_clears_risk_manager_state() -> None:
    strategy = _DummyStrategy("demo-strategy", "s-1", "MNQ")
    resources = StrategyServiceResources()
    resources._settings = SimpleNamespace(
        account_positions_channel="positions",
        redis_positions_channel=None,
        account_channel_prefix="",
        market_timezone="UTC",
    )
    resources.manager = _DummyManager(strategy)
    resources.pubsub_channel = _FakePubSub(
        [
            {
                "positions": [
                    {
                        "symbol": "MNQ",
                        "position": 0,
                    }
                ]
            }
        ]
    )
    resources.risk_manager = _DummyRiskManager()
    resources._strategies_by_symbol = {"MNQ": {1}}
    resources._position_cache["MNQ"] = SimpleNamespace(
        position=-5.0,
        unrealized_pnl=-120.0,
        loss_duration=3600.0,
        loss_started_at=datetime.now(timezone.utc),
        avg_entry_price=20123.5,
        observed_at=datetime.now(timezone.utc),
    )

    config = StrategyConfigModel(
        id=1,
        strategy_type="demo",
        title=strategy.name,
        description=None,
        enabled=True,
        parameters={},
        primary_symbol="MNQ",
    )
    resources._strategy_configs[strategy.name] = config
    resources._index_strategy_config(config)
    resources._record_strategy_identity(strategy.name, config.id)

    resources.position_subscriber = resources._create_position_subscriber()
    await resources.start_position_subscriber()
    await asyncio.wait_for(resources.position_subscriber._listener_task, timeout=1)

    assert resources.risk_manager.record_execution.await_count == 1
    assert resources.risk_manager.record_execution.await_args.kwargs["net_position"] == 0.0
    assert resources.risk_manager.record_execution.await_args.kwargs["unrealized_pnl"] is None
    assert resources.risk_manager.record_execution.await_args.kwargs["loss_duration"] == 0.0
    assert resources.risk_manager.record_execution.await_args.kwargs["avg_entry_price"] is None


@pytest.mark.asyncio
async def test_start_position_subscriber_retries_account_subscribe_on_5xx():
    resources = StrategyServiceResources()
    resources._settings = SimpleNamespace(
        account_positions_channel="positions",
        redis_positions_channel=None,
        account_channel_prefix="",
        market_timezone="UTC",
        account_subscription_retry_attempts=3,
        account_subscription_retry_backoff=0.0,
        account_subscription_retry_max_backoff=0.0,
    )
    resources.position_subscriber = _DummySubscriber()
    resources.account_client = _RetryingAccountClient()

    await resources.start_position_subscriber()

    for _ in range(100):
        if resources.account_client.subscribe_attempts >= 3:
            break
        await asyncio.sleep(0.01)

    assert resources.account_client.subscribe_attempts == 3
    task = resources.position_subscriber._listener_task
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
