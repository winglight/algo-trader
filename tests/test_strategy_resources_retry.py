import asyncio
import sys
import types
import pytest

# Avoid circular imports during test collection by stubbing heavy runtime modules
_cfg_mod = types.ModuleType("src.strategy_service.config")
setattr(_cfg_mod, "StrategyServiceSettings", type("StrategyServiceSettings", (), {}))
sys.modules.setdefault("src.strategy_service.config", _cfg_mod)
_runner_mod = types.ModuleType("src.strategy_service.live_strategy_runner")
setattr(_runner_mod, "PredictiveLiveStrategyRunner", type("PredictiveLiveStrategyRunner", (), {}))
sys.modules.setdefault("src.strategy_service.live_strategy_runner", _runner_mod)
_mon_mod = types.ModuleType("src.strategy_service.monitoring")
setattr(_mon_mod, "StrategyServiceMonitor", type("StrategyServiceMonitor", (), {}))
sys.modules.setdefault("src.strategy_service.monitoring", _mon_mod)

from src.strategy.resources import StrategyMarketDataCoordinator, StrategySubscriptionDemand
from src.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from src.common.market_data.api import MarketDataServiceUnavailable


class _FakeClient:
    def __init__(self, fail_times_start: int = 0, fail_times_list: int = 0):
        self._start_fail_remaining = fail_times_start
        self._list_fail_remaining = fail_times_list

    async def start_subscription(self, request):
        if self._start_fail_remaining > 0:
            self._start_fail_remaining -= 1
            raise MarketDataServiceUnavailable("transient", retryable=True)
        return None

    async def list_subscriptions(self):
        if self._list_fail_remaining > 0:
            self._list_fail_remaining -= 1
            raise MarketDataServiceUnavailable("transient", retryable=True)
        return []


class _CaptureRefreshClient:
    def __init__(self) -> None:
        self.last_request = None

    async def start_subscription(self, request):
        self.last_request = request
        return None


@pytest.mark.asyncio
async def test_refresh_subscription_retries_and_succeeds():
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    coord = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="test-owner",
        throttles={"bar": 1.0},
    )

    fake = _FakeClient(fail_times_start=2)
    coord._reconciliation_client = fake

    ok, _ = await coord._refresh_subscription(
        ("MNQ", "bar_5m"),
        subscription_id="MNQ",
        desired_streams=frozenset({"bar"}),
        channels={"bar": "test-bar"},
        strategy_id="s-1",
    )
    assert ok is True


@pytest.mark.asyncio
async def test_reconcile_once_retries_list_and_completes():
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    coord = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="test-owner",
        throttles={"bar": 1.0},
    )

    fake = _FakeClient(fail_times_list=1)
    coord._reconciliation_client = fake

    await coord._reconcile_once()


@pytest.mark.asyncio
async def test_refresh_subscription_falls_back_to_requested_streams_when_counts_missing():
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    coord = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="test-owner",
        throttles={"bar": 1.0},
    )
    capture = _CaptureRefreshClient()
    coord._reconciliation_client = capture

    strategy_id = "s-1"
    demand = StrategySubscriptionDemand(
        symbol="MNQ",
        timeframe="bar_1m",
        streams=frozenset({"bar"}),
        channels={"bar": "market.bar-MNQ-1m"},
    )
    key = ("MNQ", "bar_1m")
    coord._strategy_targets[strategy_id] = {key: demand}
    coord._subscription_counts[key] = StrategyMarketDataCoordinator._SubscriptionState(
        total=1,
        stream_counts={},
        active_streams=frozenset(),
        channels={},
        subscription_id="sub-1",
    )

    refreshed = await coord.refresh_subscription(strategy_id)

    assert refreshed is True
    assert capture.last_request is not None
    assert capture.last_request.enable_bars is True
