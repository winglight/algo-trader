import asyncio
from pathlib import Path
import types
import pytest
import sys
import types as _pytypes

# 规避策略服务包的 __init__ 导致的循环导入：注入最小 stub
_pkg = _pytypes.ModuleType("src.strategy_service")
_pkg.__path__ = [
    str(Path(__file__).resolve().parents[1] / "src" / "strategy_service")
]
_cfg = _pytypes.ModuleType("src.strategy_service.config")
class StrategyServiceSettings:  # minimal stub
    pass
_cfg.StrategyServiceSettings = StrategyServiceSettings
_pkg.config = _cfg
_ldr = _pytypes.ModuleType("src.strategy_service.live_strategy_runner")
class PredictiveLiveStrategyRunner:  # minimal stub
    pass
_ldr.PredictiveLiveStrategyRunner = PredictiveLiveStrategyRunner
_pkg.live_strategy_runner = _ldr
_mon = _pytypes.ModuleType("src.strategy_service.monitoring")
class StrategyServiceMonitor:  # minimal stub
    pass
_mon.StrategyServiceMonitor = StrategyServiceMonitor
_pkg.monitoring = _mon
sys.modules["src.strategy_service"] = _pkg
sys.modules["src.strategy_service.config"] = _cfg
sys.modules["src.strategy_service.live_strategy_runner"] = _ldr
sys.modules["src.strategy_service.monitoring"] = _mon

from src.strategy.resources import StrategyServiceResources, StrategySubscriptionDemand


class _StubCoordinator:
    def __init__(self) -> None:
        self.ensure_calls = []
        self.release_calls = []
        self.sync_desired = None

    def get_event_loop(self):
        return None

    async def ensure(self, strategy_id, demand, *, metadata=None, lock_timeout=None):
        self.ensure_calls.append((strategy_id, demand, metadata))
        return types.SimpleNamespace(success=True, subscription_id="sub-1")

    async def release(self, strategy_id, *, lock_timeout=None):
        self.release_calls.append(strategy_id)

    async def sync(self, desired, *, metadata_provider=None, lock_timeout=None):
        self.sync_desired = desired
        return True


class _StubRunner:
    def __init__(self) -> None:
        self._on_started = None
        self._on_stopped = None

    def add_lifecycle_listener(self, *, on_started=None, on_stopped=None):
        self._on_started = on_started
        self._on_stopped = on_stopped

    async def trigger_started(self, strategy):
        if self._on_started:
            await self._on_started(strategy)


class _DummyStrategy:
    def __init__(self, name: str) -> None:
        self.name = name
        self.enabled = True
        self.active = True


@pytest.mark.asyncio
async def test_attach_handlers_ensures_bar_subscription_without_position():
    demand = StrategySubscriptionDemand(
        symbol="TEST", timeframe="bar_1m", streams=frozenset({"bar"}), channels={}
    )

    class _TestResources(StrategyServiceResources):
        def __init__(self, demand):
            super().__init__()
            self._demand = demand
        def derive_subscription_target(self, strategy):  # type: ignore[override]
            return self._demand
        def snapshot_position(self, strategy_id, symbol):  # type: ignore[override]
            return 0

    resources = _TestResources(demand)
    coordinator = _StubCoordinator()
    resources.subscription_coordinator = coordinator

    runner = _StubRunner()
    resources.attach_market_data_handlers(runner)

    await runner.trigger_started(_DummyStrategy("s1"))

    assert len(coordinator.ensure_calls) == 1
    sid, ensured_demand, metadata = coordinator.ensure_calls[0]
    assert sid == "s1"
    assert ensured_demand.streams == frozenset({"bar"})


@pytest.mark.asyncio
async def test_seed_subscriptions_includes_bar_demand_without_position():
    demand = StrategySubscriptionDemand(
        symbol="TEST", timeframe="bar_1m", streams=frozenset({"bar"}), channels={}
    )

    class _TestResources(StrategyServiceResources):
        def __init__(self, demand):
            super().__init__()
            self._demand = demand
        def derive_subscription_target(self, strategy):  # type: ignore[override]
            return self._demand
        def snapshot_position(self, strategy_id, symbol):  # type: ignore[override]
            return 0

    resources = _TestResources(demand)
    coordinator = _StubCoordinator()
    resources.subscription_coordinator = coordinator

    dummy = _DummyStrategy("s1")
    resources.manager.iter_strategies = lambda: [dummy]  # type: ignore[attr-defined]

    ok = await resources.seed_market_data_subscriptions()
    assert ok is True
    assert isinstance(coordinator.sync_desired, dict)
    assert "s1" in coordinator.sync_desired
    assert coordinator.sync_desired["s1"] == demand


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_registered_strategy_without_running_consumer_does_not_subscribe(active):
    from types import SimpleNamespace
    resources = StrategyServiceResources()
    coordinator = _StubCoordinator()
    resources.subscription_coordinator = coordinator
    strategy = _DummyStrategy("Brr")
    strategy.active = active
    resources.manager.iter_strategies = lambda: [strategy]
    resources._market_data_runner = SimpleNamespace(is_strategy_running=lambda name: False)
    assert await resources.seed_market_data_subscriptions()
    assert coordinator.sync_desired == {}
