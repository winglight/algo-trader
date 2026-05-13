from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.strategies.brr_strategy import BRRStrategy
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.strategies.candle import CandleSubscriptionStrategy


class _Facade:
    async def refresh_subscription(self, name: str) -> bool:
        return True


class _StartupFacade:
    def __init__(self) -> None:
        self.ensure_calls: list[tuple[str, str, str | None, str | None]] = []

    async def market_data_ready(self, strategy_id: str | None = None) -> tuple[bool, str | None]:
        return False, "market_data_health_request_failed"

    async def ensure_bar_subscription(
        self,
        strategy_id: str,
        *,
        symbol: str,
        timeframe: str | None,
        channel: str | None = None,
        metadata=None,
    ) -> bool:
        self.ensure_calls.append((strategy_id, symbol, timeframe, channel))
        return True

    async def is_strategy_registered(self, strategy_id: str) -> bool:
        return True


class _SignalOnCandleStrategy(CandleSubscriptionStrategy):
    async def on_candle(self, candle):  # noqa: ANN001
        self.queue_order(
            {
                "side": "BUY",
                "quantity": 1,
                "symbol": self.symbol,
                "metadata": {"interval_end": candle["end"].isoformat()},
            }
        )


@pytest.mark.asyncio
async def test_check_bar_stream_health_skips_recovery_when_recent_closed_bar_exists() -> None:
    strategy = CandleSubscriptionStrategy(name="CandleGuard", symbol="NQ", interval="1m")
    strategy.active = True
    strategy.enabled = True
    strategy._market_data_subscription_health = _Facade()
    strategy._last_bar_received_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    strategy._last_bar_received_at_by_interval["1m"] = strategy._last_bar_received_at

    called = False

    async def _sentinel_recover(**_: object) -> bool:
        nonlocal called
        called = True
        return True

    strategy._recover_from_bar_inactivity = _sentinel_recover  # type: ignore[method-assign]

    await strategy._check_bar_stream_health()

    assert called is False


@pytest.mark.asyncio
async def test_check_bar_stream_health_recovers_when_any_interval_stale() -> None:
    strategy = CandleSubscriptionStrategy(name="CandleGuardMulti", symbol="NQ", interval="1m")
    strategy.intervals = ["1m", "1h"]
    strategy.active = True
    strategy.enabled = True
    strategy._market_data_subscription_health = _Facade()
    strategy._last_bar_received_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    strategy._last_bar_received_at_by_interval["1m"] = strategy._last_bar_received_at
    strategy._last_bar_received_at_by_interval["1h"] = (
        datetime.now(timezone.utc) - timedelta(hours=3)
    )

    called = False

    async def _sentinel_recover(**_: object) -> bool:
        nonlocal called
        called = True
        return True

    strategy._recover_from_bar_inactivity = _sentinel_recover  # type: ignore[method-assign]

    await strategy._check_bar_stream_health()

    assert called is True


@pytest.mark.asyncio
async def test_open_bar_payload_does_not_refresh_strategy_liveness_timestamp() -> None:
    strategy = CandleSubscriptionStrategy(name="CandleOpenPayload", symbol="NQ", interval="1m")
    strategy.active = True
    strategy.enabled = True
    previous = datetime.now(timezone.utc) - timedelta(minutes=12)
    strategy._last_bar_received_at = previous

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    await strategy._handle_runner_bar_payload(
        {
            "bar": {
                "symbol": "NQ",
                "interval": "1m",
                "start": (now - timedelta(minutes=1)).isoformat(),
                "end": now.isoformat(),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": False,
            }
        }
    )

    assert strategy._last_bar_received_at == previous


def test_strategy_overrides_accept_interval_health_check_signature() -> None:
    brr = BRRStrategy()
    dip = BuyTheDipStrategy()

    assert brr._bar_inactivity_threshold_seconds("1m") >= 300.0
    assert dip._bar_inactivity_threshold_seconds("5m") >= 300.0


def test_candle_symbol_alias_matching_accepts_futures_contract_symbol() -> None:
    strategy = CandleSubscriptionStrategy(name="AliasCheck", symbol="MYM", interval="5m")
    assert strategy._accept_tick({"symbol": "MYMZ6"}) is True
    assert strategy._accept_tick({"symbol": "FUT:MYMZ6"}) is True
    assert strategy._accept_tick({"symbol": "MNQZ6"}) is False


def test_candle_symbol_aliases_refresh_after_symbol_parameter_update() -> None:
    strategy = CandleSubscriptionStrategy(name="AliasRefresh", symbol="MYM", interval="1m")
    strategy.apply_parameter_updates({"symbol": "MNQ"})
    assert strategy._accept_tick({"symbol": "MNQ"}) is True
    assert strategy._accept_tick({"symbol": "MNQZ6"}) is True


def test_clear_listener_task_preserves_restarted_candle_listener() -> None:
    strategy = CandleSubscriptionStrategy(name="ListenerRace", symbol="MNQ", interval="1m")
    stale_task = object()
    replacement_task = object()

    strategy._listener_task = replacement_task
    strategy._clear_listener_task(stale_task)  # type: ignore[arg-type]

    assert strategy._listener_task is replacement_task


def test_clear_listener_task_removes_current_candle_listener() -> None:
    strategy = CandleSubscriptionStrategy(name="ListenerRace", symbol="MNQ", interval="1m")
    current_task = object()

    strategy._listener_task = current_task
    strategy._clear_listener_task(current_task)  # type: ignore[arg-type]

    assert strategy._listener_task is None


@pytest.mark.asyncio
async def test_unified_startup_backfill_prefers_cached_history_over_forced_ib() -> None:
    strategy = CandleSubscriptionStrategy(name="BackfillMode", symbol="MNQ", interval="5m")
    strategy._use_unified_data = True
    strategy._telemetry_update_phase_metrics = lambda *args, **kwargs: None  # type: ignore[method-assign]
    strategy._telemetry_log = lambda *args, **kwargs: None  # type: ignore[method-assign]
    strategy._on_subscription_connected = lambda *args, **kwargs: None  # type: ignore[method-assign]
    strategy._schedule_coroutine = lambda coro: getattr(coro, "close", lambda: None)()  # type: ignore[method-assign]
    strategy._check_bar_stream_health = lambda: None  # type: ignore[method-assign]
    strategy._schedule_periodic_health_check = lambda: None  # type: ignore[method-assign]
    strategy._retry_history_backfill_after_delay = lambda: None  # type: ignore[method-assign]

    force_ib_flags: list[bool] = []

    async def _capture_history(**kwargs):
        force_ib_flags.append(bool(kwargs.get("force_ib")))
        return []

    strategy._load_history_records = _capture_history  # type: ignore[method-assign]

    class _Manager:
        def __init__(self) -> None:
            self.event_bus = SimpleNamespace(subscribe=lambda *args, **kwargs: object())

        async def subscribe(self, request):  # noqa: ANN001
            return object()

    strategy._data_layer_manager = _Manager()  # type: ignore[assignment]

    await strategy._ensure_unified_subscription()

    assert force_ib_flags
    assert all(flag is False for flag in force_ib_flags)


@pytest.mark.asyncio
async def test_transient_market_data_health_failure_does_not_block_subscription_registration() -> None:
    strategy = CandleSubscriptionStrategy(name="StartupRetry", symbol="MNQ", interval="5m")
    strategy.active = True
    strategy.enabled = True
    strategy._use_unified_data = True
    strategy.intervals = ["5m", "1h"]
    strategy._telemetry_set_phase_status = lambda *args, **kwargs: None  # type: ignore[method-assign]
    strategy._telemetry_log = lambda *args, **kwargs: None  # type: ignore[method-assign]
    strategy._subscription_wait_state_changed = lambda *args, **kwargs: True  # type: ignore[method-assign]

    facade = _StartupFacade()
    strategy._coordinator_facade = lambda: facade  # type: ignore[method-assign]

    started: list[bool] = []

    async def _capture_start() -> bool:
        started.append(True)
        return True

    strategy._start_unified_subscription = _capture_start  # type: ignore[method-assign]

    await strategy._await_market_data_ready_and_subscribe()

    assert started == [True]
    assert [call[2] for call in facade.ensure_calls] == ["5m", "1h"]


@pytest.mark.asyncio
async def test_recent_snapshot_bar_allows_order_queue() -> None:
    strategy = _SignalOnCandleStrategy(name="SnapshotRecent", symbol="MNQ", interval="1m")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    end = now - timedelta(minutes=1)
    start = end - timedelta(minutes=1)

    await strategy._handle_runner_bar_payload(
        {
            "bar": {
                "symbol": "MNQ",
                "interval": "1m",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": True,
                "is_snapshot": True,
            },
            "is_snapshot": True,
        }
    )

    orders = await strategy.generate_orders()
    assert len(orders) == 1
    assert orders[0]["side"] == "BUY"


@pytest.mark.asyncio
async def test_stale_snapshot_bar_still_suppresses_order_queue() -> None:
    strategy = _SignalOnCandleStrategy(name="SnapshotStale", symbol="MNQ", interval="1m")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    end = now - timedelta(minutes=15)
    start = end - timedelta(minutes=1)

    await strategy._handle_runner_bar_payload(
        {
            "bar": {
                "symbol": "MNQ",
                "interval": "1m",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
                "is_closed": True,
                "is_snapshot": True,
            },
            "is_snapshot": True,
        }
    )

    orders = await strategy.generate_orders()
    assert orders == []
