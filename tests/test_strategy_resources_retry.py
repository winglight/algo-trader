import asyncio
import sys
import threading
import types
from datetime import datetime, timezone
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

from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategyServiceResources,
    StrategySubscriptionDemand,
    _resolve_strategy_streams,
)
from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient, MarketDataServiceUnavailable
from src.strategies.news_llm_trade_strategy import NewsLlmTradeStrategy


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


class _CaptureRefreshClient(MarketDataServiceClient):
    def __init__(self) -> None:
        super().__init__("http://localhost:8000")
        self.last_request = None
        self.start_calls = 0
        self.list_calls = 0

    async def start_subscription(self, request):
        self.start_calls += 1
        self.last_request = request
        return None

    async def list_subscriptions(self):
        self.list_calls += 1
        return []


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
    assert capture.last_request.bar_timeframe == "bar_1m"
    assert capture.last_request.force_restart is False


@pytest.mark.asyncio
async def test_refresh_subscription_records_refresh_without_marking_recovered():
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
        stream_counts={"bar": 1},
        active_streams=frozenset({"bar"}),
        channels={"bar": "market.bar-MNQ-1m"},
        subscription_id="sub-1",
    )
    existing_success = datetime.now(timezone.utc)
    health = coord._get_or_create_health(strategy_id)
    health.last_success_at = existing_success
    health.last_failure_reason = "bar_stream_stale"

    refreshed = await coord.refresh_subscription(strategy_id)

    assert refreshed is True
    assert health.last_refresh_at is not None
    assert health.last_success_at == existing_success
    assert health.last_failure_reason == "bar_stream_stale"


@pytest.mark.asyncio
async def test_reconcile_once_refreshes_missing_latest_price_stream(monkeypatch) -> None:
    monkeypatch.setattr("src.strategy.resources.is_market_open", lambda *_args, **_kwargs: True)
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    coord = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={"latest_price": 0.5},
    )
    capture = _CaptureRefreshClient()
    coord._reconciliation_client = capture

    strategy_id = "Trend Coded Signal"
    demand = StrategySubscriptionDemand(
        symbol="M2K",
        timeframe=None,
        streams=frozenset({"latest_price"}),
        channels={"latest_price": "market.price.latest-M2K"},
    )
    key = ("M2K", None)
    coord._strategy_targets[strategy_id] = {key: demand}
    coord._subscription_counts[key] = StrategyMarketDataCoordinator._SubscriptionState(
        total=1,
        stream_counts={"latest_price": 1},
        active_streams=frozenset(),
        channels={"latest_price": "market.price.latest-M2K"},
        subscription_id="M2K",
        subscribers={
            strategy_id: StrategyMarketDataCoordinator._SubscriberInfo(
                streams=frozenset({"latest_price"}),
                metadata={"strategy_name": strategy_id},
            )
        },
    )

    await coord._reconcile_once()

    assert capture.list_calls == 1
    assert capture.start_calls == 1
    assert capture.last_request is not None
    assert capture.last_request.enable_ticker is False
    assert capture.last_request.enable_latest_price is True
    assert capture.last_request.force_restart is False


def test_ensure_targets_lock_is_shared_across_event_loops():
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    coord = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="test-owner",
        throttles={"bar": 1.0},
    )

    hold_lock = threading.Event()
    entered_critical = threading.Event()
    call_count = {"value": 0}

    async def _fake_ensure_target_locked(strategy_id, demand, metadata):
        call_count["value"] += 1
        if call_count["value"] == 1:
            entered_critical.set()
            while not hold_lock.is_set():
                await asyncio.sleep(0.01)
        return StrategyMarketDataCoordinator.EnsureOutcome(success=True)

    coord._ensure_target_locked = _fake_ensure_target_locked  # type: ignore[method-assign]

    demand = StrategySubscriptionDemand(
        symbol="MNQ",
        timeframe="bar_1m",
        streams=frozenset({"bar"}),
        channels={"bar": "market.bar-MNQ-1m"},
    )

    first_result: dict[str, object] = {}
    second_result: dict[str, object] = {}

    def _run_first() -> None:
        try:
            first_result["value"] = asyncio.run(
                coord.ensure_targets("s-first", [demand], lock_timeout=1.0)
            )
        except Exception as exc:  # pragma: no cover - regression guard
            first_result["error"] = exc

    def _run_second() -> None:
        try:
            second_result["value"] = asyncio.run(
                coord.ensure_targets("s-second", [demand], lock_timeout=0.05)
            )
        except Exception as exc:  # pragma: no cover - regression guard
            second_result["error"] = exc

    first_thread = threading.Thread(target=_run_first, daemon=True)
    first_thread.start()
    assert entered_critical.wait(timeout=1.0), "first ensure_targets did not reach critical section"

    second_thread = threading.Thread(target=_run_second, daemon=True)
    second_thread.start()
    second_thread.join(timeout=2.0)
    assert not second_thread.is_alive(), "second ensure_targets call did not finish in time"

    hold_lock.set()
    first_thread.join(timeout=2.0)
    assert not first_thread.is_alive(), "first ensure_targets call did not finish in time"

    assert "error" not in first_result
    assert first_result.get("value") is True
    assert "error" not in second_result
    assert second_result.get("value") is False


def test_clone_subscriber_entry_normalises_timestamps_and_timeframe() -> None:
    payload = {
        "ownerId": "strategy-service",
        "source": "Mrs",
        "pushedAt": "2026-05-01T10:42:06.039792+00:00",
        "subscribedAt": "2026-05-01T10:23:07.339758+00:00",
        "bar_timeframe": "bar_5m",
    }
    cloned = StrategyMarketDataCoordinator._clone_subscriber_entry(payload)
    assert cloned.get("owner_id") == "strategy-service"
    assert cloned.get("pushed_at") == payload["pushedAt"]
    assert cloned.get("subscribed_at") == payload["subscribedAt"]
    assert cloned.get("timeframe") == "bar_5m"

    payload = {
        "owner_id": "strategy-service",
        "source": "Mrs",
        "attachments": [
            {
                "pushed_at": "2026-05-01T10:42:06.039792+00:00",
                "subscribed_at": "2026-05-01T10:23:07.339758+00:00",
                "metadata": {"timeframe": "bar_5m"},
            }
        ],
    }
    cloned = StrategyMarketDataCoordinator._clone_subscriber_entry(payload)
    assert cloned.get("timeframe") == "bar_5m"
    assert cloned.get("pushed_at") == "2026-05-01T10:42:06.039792+00:00"
    assert cloned.get("subscribed_at") == "2026-05-01T10:23:07.339758+00:00"


def test_news_llm_trade_strategy_preserves_news_signal_stream_identity():
    strategy = NewsLlmTradeStrategy(name="NewsTrade")
    strategy.symbol = "MNQ"
    strategy.set_dependencies(dom_channel="market.dom")

    assert _resolve_strategy_streams(strategy) == frozenset({"news_signal"})


def test_news_llm_trade_strategy_does_not_create_market_data_targets():
    resources = StrategyServiceResources()
    strategy = NewsLlmTradeStrategy(name="NewsTrade")
    strategy.symbol = "MNQ"
    strategy.set_dependencies(dom_channel="market.dom")

    assert resources.derive_subscription_targets(strategy) == ()


def test_ticker_stream_requirement_creates_latest_price_target():
    resources = StrategyServiceResources()
    strategy = types.SimpleNamespace(
        name="TickerLegacy",
        strategy_type="custom",
        symbol="SPY",
        required_market_data_streams=("ticker",),
    )

    targets = resources.derive_subscription_targets(strategy)

    assert len(targets) == 1
    assert targets[0].symbol == "SPY"
    assert targets[0].streams == frozenset({"latest_price"})
