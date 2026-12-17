from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio
import logging
from typing import Sequence

import pytest

import src.risk_service.subscribers as subscribers_module
from src.risk_service.config import RiskServiceSettings
from src.risk_service.application import _resolve_market_data_redis_channel
from src.risk_service.service import RiskService
from src.risk_service.state import PositionState, PriceState, RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor, _price_matches_position
from src.risk.models import PositionLimit, RiskRule
from ati_shared_sdk.common.account_api import AccountPositionsResponse


@pytest.mark.asyncio
async def test_account_http_refresh_preserves_position_and_market_times():
    now = datetime.now(timezone.utc)
    observed_position = now - timedelta(seconds=120)
    observed_price = now - timedelta(seconds=70)
    payload = AccountPositionsResponse.model_validate({
        "account": "fixture", "currency": "USD", "updated_at": now, "count": 1,
        "positions": [{"account": "fixture", "symbol": "MNQ", "position": -1,
                       "avg_cost": 27784, "mark_price": 27798.5, "updated_at": observed_position,
                       "market_price_updated_at": observed_price}],
    }).model_dump()
    store = RiskStateStore()
    positions = await store.update_positions(payload)
    prices = await store.update_account_prices(payload)
    assert positions[0].updated_at == observed_position
    assert prices[0].account_timestamp == observed_price
    assert prices[0].best_live_price(now=now, ticker_stale_seconds=5, account_stale_seconds=60) is None

    payload["positions"][0]["market_price_updated_at"] = None
    assert await RiskStateStore().update_account_prices(payload) == ()


@pytest.mark.asyncio
async def test_fill_event_hydrates_and_evaluates_position_immediately() -> None:
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    position = PositionState(symbol="MNQ", quantity=1.0, avg_cost=29185.0)
    refresh_reasons: list[str] = []
    evaluated: list[tuple[PositionState, ...]] = []

    async def _refresh(*, reason: str) -> tuple[PositionState, ...]:
        refresh_reasons.append(reason)
        return (position,)

    async def _evaluate(positions: Sequence[PositionState]) -> None:
        evaluated.append(tuple(positions))

    async def _publish() -> None:
        return None

    service.refresh_positions_from_account = _refresh  # type: ignore[method-assign]
    service.publish_exit_summary_snapshot = _publish  # type: ignore[method-assign]
    monitor._evaluate_positions = _evaluate  # type: ignore[method-assign]

    await monitor._recover_positions_after_fill(
        {
            "symbol": "MNQ",
            "fill_delta": 1,
            "reduce_only": False,
            "position_effect": "OPEN",
        }
    )

    assert refresh_reasons == ["orders_fill"]
    assert evaluated == [(position,)]


@pytest.mark.asyncio
async def test_fill_event_alerts_when_entry_position_never_converges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    alerts: list[tuple[str, str, int]] = []

    async def _refresh(*, reason: str) -> tuple[PositionState, ...]:
        return tuple()

    async def _alert(*, symbol: str, reason: str, attempts: int) -> None:
        alerts.append((symbol, reason, attempts))

    service.refresh_positions_from_account = _refresh  # type: ignore[method-assign]
    service.publish_position_sync_alert = _alert  # type: ignore[method-assign]

    await monitor._recover_positions_after_fill(
        {
            "symbol": "MNQ",
            "fill_delta": 1,
            "reduce_only": False,
            "position_effect": "OPEN",
        }
    )

    assert alerts == [("MNQ", "position_missing_after_entry_fill", 1)]


@pytest.mark.asyncio
async def test_subscription_supervisor_restarts_completed_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subscribers_module, "_SUBSCRIPTION_RESTART_DELAY_SECONDS", 0.0)
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    calls: list[str] = []

    async def _consumer(channel: str) -> None:
        calls.append(channel)
        if len(calls) == 2:
            monitor._shutdown.set()

    await monitor._supervise_subscription("position", _consumer, "account.positions")

    assert calls == ["account.positions", "account.positions"]


def test_price_matches_position_by_contract_id():
    position = PositionState(
        symbol="M2K",
        quantity=1.0,
        avg_cost=2507.5,
        contract_id=750150189,
        local_symbol="M2KM6",
    )
    matching = PriceState(symbol="M2K", contract_id=750150189, local_symbol="M2KM6")
    stale = PriceState(symbol="M2K", contract_id=750150181, local_symbol="M2KH6")
    assert _price_matches_position(matching, position) is True
    assert _price_matches_position(stale, position) is False


def test_price_without_identifiers_does_not_match_identified_position():
    position = PositionState(
        symbol="MNQ",
        quantity=1.0,
        avg_cost=24691.0,
        contract_id=770561201,
        local_symbol="MNQM6",
    )
    unidentified = PriceState(symbol="MNQ")
    assert _price_matches_position(unidentified, position) is False


def test_risk_monitor_uses_fresh_account_price_when_ticker_is_stale():
    settings = RiskServiceSettings(price_ticker_stale_seconds=3.0, price_account_stale_seconds=15.0)
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)

    price = PriceState(
        symbol="MNQ",
        last=29089.0,
        timestamp=now - timedelta(seconds=8),
        account_price=29187.75,
        account_timestamp=now - timedelta(seconds=1),
    )

    assert monitor._resolve_market_price(price) == 29187.75


def test_risk_monitor_rejects_stale_ticker_and_stale_account_price():
    settings = RiskServiceSettings(price_ticker_stale_seconds=3.0, price_account_stale_seconds=15.0)
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)

    price = PriceState(
        symbol="MNQ",
        last=29089.0,
        timestamp=now - timedelta(seconds=8),
        account_price=29187.75,
        account_timestamp=now - timedelta(seconds=16),
    )

    assert monitor._resolve_market_price(price) is None


def test_risk_monitor_default_freshness_matches_latest_price_cadence():
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)

    price = PriceState(
        symbol="SPY",
        last=752.42,
        timestamp=now - timedelta(seconds=15),
        local_symbol="SPY",
        contract_id=756733,
    )

    assert settings.price_ticker_stale_seconds == 5.0
    assert monitor._resolve_market_price(price) is None


@pytest.mark.asyncio
async def test_risk_monitor_price_scale_correction_does_not_rescale_atr() -> None:
    settings = RiskServiceSettings(
        price_ticker_stale_seconds=60.0,
        price_account_stale_seconds=60.0,
    )
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    monitor._market_open_for_position = lambda _position: (True, None)  # type: ignore[method-assign]
    captured = []

    async def _capture_evaluate(context, **_):
        captured.append(context)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    service.engine.upsert_rule(
        RiskRule(
            id="10",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )
    store._atr_values["MNQ"] = {"5m": 25.75, "1d": 80.25}  # noqa: SLF001
    now = datetime.now(timezone.utc)
    position = PositionState(
        symbol="MNQ",
        quantity=3.0,
        avg_cost=30490.0,
        local_symbol="MNQU6",
        contract_id=793356225,
        price_scale=1000.0,
    )
    price = PriceState(
        symbol="MNQ",
        last=30.489,
        timestamp=now,
        local_symbol="MNQU6",
        contract_id=793356225,
    )

    await monitor._evaluate_position(position, price)

    assert len(captured) == 1
    assert captured[0].market_price == pytest.approx(30489.0)
    assert captured[0].atr_value == pytest.approx(25.75)
    assert captured[0].daily_atr == pytest.approx(80.25)


@pytest.mark.asyncio
async def test_risk_monitor_skips_closed_market_position_without_live_price() -> None:
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    monitor._market_open_for_position = lambda _position: (False, None)  # type: ignore[method-assign]
    evaluated: list[str] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.symbol)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    position = PositionState(
        symbol="SPY",
        quantity=30.0,
        avg_cost=756.61000335,
        sec_type="STK",
        exchange="SMART",
        local_symbol="SPY",
        contract_id=756733,
    )

    await monitor._evaluate_position(position, None)

    assert evaluated == []


@pytest.mark.asyncio
async def test_risk_monitor_skips_disabled_symbol_position() -> None:
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    evaluated: list[str] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.symbol)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    position = PositionState(
        symbol="IBKR",
        quantity=2.133,
        avg_cost=34.058556,
        sec_type="STK",
        exchange="SMART",
        local_symbol="IBKR",
        contract_id=43645865,
        updated_at=datetime.now(timezone.utc),
    )
    price = PriceState(
        symbol="IBKR",
        last=92.75,
        timestamp=datetime.now(timezone.utc),
        local_symbol="IBKR",
        contract_id=43645865,
    )

    await monitor._evaluate_position(position, price)

    assert evaluated == []


@pytest.mark.asyncio
async def test_stale_market_price_skips_evaluation_and_throttles_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = RiskServiceSettings(
        price_ticker_stale_seconds=3.0,
        price_account_stale_seconds=15.0,
        position_snapshot_restart_url=None,
    )
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    monitor._market_open_for_position = lambda _position: (True, None)  # type: ignore[method-assign]
    evaluated: list[str] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.symbol)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    stale_timestamp = datetime.now(timezone.utc) - timedelta(seconds=8)
    position = PositionState(
        symbol="SPY",
        quantity=50.0,
        avg_cost=756.030004,
        sec_type="STK",
        exchange="SMART",
        local_symbol="SPY",
        contract_id=756733,
        updated_at=datetime.now(timezone.utc),
    )
    price = PriceState(
        symbol="SPY",
        last=752.42,
        timestamp=stale_timestamp,
        local_symbol="SPY",
        contract_id=756733,
    )

    with caplog.at_level(logging.WARNING, logger="src.risk_service.subscribers"):
        await monitor._evaluate_position(position, price)
        await monitor._evaluate_position(position, price)

    assert evaluated == []
    assert caplog.text.count("Risk evaluation has no live market-data price") == 1


@pytest.mark.asyncio
async def test_fresh_market_price_evaluates_stale_position_snapshot() -> None:
    settings = RiskServiceSettings(
        price_ticker_stale_seconds=30.0,
        position_snapshot_stale_seconds=15.0,
    )
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    evaluated: list[str] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.symbol)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    position = PositionState(
        symbol="SPY",
        quantity=50.0,
        avg_cost=756.030004,
        sec_type="STK",
        exchange="SMART",
        local_symbol="SPY",
        contract_id=756733,
        updated_at=datetime.now(timezone.utc) - timedelta(seconds=45),
    )
    price = PriceState(
        symbol="SPY",
        last=753.91,
        timestamp=datetime.now(timezone.utc),
        local_symbol="SPY",
        contract_id=756733,
    )

    await monitor._evaluate_position(position, price)

    assert evaluated == ["SPY"]


@pytest.mark.asyncio
async def test_position_payload_updates_account_price_for_risk_evaluation() -> None:
    settings = RiskServiceSettings(
        price_ticker_stale_seconds=3.0,
        price_account_stale_seconds=15.0,
    )
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    now = datetime.now(timezone.utc)
    payload = {
        "updated_at": now.isoformat(),
        "positions": [
            {
                "symbol": "M2K",
                "position": 2.0,
                "avg_cost": 2920.674,
                "sec_type": "FUT",
                "local_symbol": "M2KM6",
                "contract_id": 770561189,
                "market_price": 2920.1,
                "market_price_updated_at": (now - timedelta(seconds=1)).isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    }
    pubsub = _SinglePayloadPubSub(payload)
    monitor = RiskDataMonitor(settings, service, pubsub=pubsub, state_store=store)  # type: ignore[arg-type]
    evaluated: list[float | None] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.market_price)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]

    await monitor._consume_positions("account.positions")

    matched = await store.get_price("M2K", local_symbol="M2KM6", contract_id=770561189)
    assert matched is not None
    assert matched.account_price == 2920.1
    assert evaluated == [2920.1]


@pytest.mark.asyncio
async def test_position_trigger_waits_for_market_data_price(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = RiskServiceSettings()
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    evaluated: list[str] = []

    async def _capture_evaluate(context, **_):
        evaluated.append(context.symbol)
        return tuple()

    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    position = PositionState(
        symbol="MNQ",
        quantity=1.0,
        avg_cost=30425.81,
        sec_type="FUT",
        local_symbol="MNQM6",
        contract_id=770561201,
        updated_at=datetime.now(timezone.utc),
    )

    with caplog.at_level(logging.WARNING, logger="src.risk_service.subscribers"):
        await monitor._evaluate_positions([position])

    assert evaluated == []
    assert "Risk evaluation has no live market-data price" not in caplog.text


def test_risk_market_data_channel_resolution_prefers_latest_price_pattern() -> None:
    config = SimpleNamespace(
        redis=SimpleNamespace(
            channels={"latest_price": "market.price.latest"},
            channel_patterns={"latest_price": "market.price.latest-*"},
        )
    )

    assert (
        _resolve_market_data_redis_channel(
            config,
            "latest_price",
            "fallback.latest",
            prefer_pattern=True,
        )
        == "market.price.latest-*"
    )


@pytest.mark.asyncio
async def test_risk_monitor_subscribes_latest_price_pattern_channel() -> None:
    settings = RiskServiceSettings(
        market_data_latest_price_channel="market.price.latest-*",
        market_data_bar_channel="",
        account_positions_channel="",
        orders_fill_channel="",
    )
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    pubsub = _RecordingPubSub()
    monitor = RiskDataMonitor(settings, service, pubsub=pubsub, state_store=store)  # type: ignore[arg-type]

    await monitor.start()
    await asyncio.sleep(0)
    await monitor.stop()

    assert pubsub.channels == [
        "market.price.latest-*", "orders.status",
        "broker_runner.connection_state", "broker_runner.account_binding.changed",
    ]


class _RecordingPubSub:
    def __init__(self) -> None:
        self.channels: list[str] = []

    async def listen(self, channel: str):
        self.channels.append(channel)
        return _NeverListener()


class _RecordingPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object]] = []

    async def publish(self, channel: str, message):
        self.messages.append((channel, message))
        return 1


@pytest.mark.asyncio
async def test_exit_summary_publish_evaluates_cached_position_breach() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    now = datetime.now(timezone.utc)
    await store.update_positions(
        {
            "updated_at": now.isoformat(),
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -4,
                    "avg_cost": 28845.815,
                    "contract_id": 770561201,
                    "local_symbol": "MNQM6",
                    "updated_at": now.isoformat(),
                }
            ],
        }
    )
    await store.update_price(
        {
            "symbol": "MNQ",
            "price": 28897.0,
            "observed_at": now.isoformat(),
            "contract_id": 770561201,
            "local_symbol": "MNQM6",
        }
    )
    store._atr_values["MNQ"] = {"5m": 23.125}  # noqa: SLF001
    publisher = _RecordingPublisher()
    service = RiskService(RiskServiceSettings(), publisher=publisher, state_store=store)  # type: ignore[arg-type]
    service.engine.upsert_rule(
        RiskRule(
            id="10",
            symbol="MNQ",
            enabled=True,
            position_limit=PositionLimit(max_net=4.0),
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    await service.publish_exit_summary_snapshot(symbol="MNQ", force=True)

    events = await service.list_recent_events_for_rule("10")
    assert len(events) == 1
    assert events[0].actions


class _SinglePayloadPubSub:
    def __init__(self, payload):
        self.payload = payload

    async def listen(self, channel: str):
        return _SinglePayloadListener(self.payload)


class _SinglePayloadListener:
    def __init__(self, payload):
        self.payload = payload
        self._sent = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._sent:
            raise StopAsyncIteration
        self._sent = True
        return self.payload


class _NeverListener:
    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(3600)
        raise StopAsyncIteration


@pytest.mark.asyncio
async def test_subscription_refusal_recovers_with_new_source_and_does_not_replay_idle_prices(monkeypatch):
    from types import SimpleNamespace as N
    from unittest.mock import AsyncMock, Mock
    from tests.orders.test_options_journal_push import until
    monkeypatch.setattr('src.risk_service.subscribers._SUBSCRIPTION_RESTART_DELAY_SECONDS', .01)
    queue = asyncio.Queue()
    closed = []
    async def listener():
        try:
            while True:
                yield await queue.get()
        finally:
            closed.append(True)
    pubsub = N(listen=AsyncMock(side_effect=[ValueError('invalid subscription'), listener()]))
    store = N(update_price=AsyncMock(return_value=None))
    monitor = RiskDataMonitor(Mock(), Mock(), pubsub, store)
    task = asyncio.create_task(monitor._supervise_subscription('price', monitor._consume_prices, 'synthetic.prices'))
    try:
        await until(lambda: pubsub.listen.await_count == 2)
        assert not task.done()
        queue.put_nowait({'symbol': 'SPY', 'last_price': 10})
        await until(lambda: store.update_price.await_count == 1)
        for _ in range(20): await asyncio.sleep(0)
        assert pubsub.listen.await_count == 2 and store.update_price.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("account_is_newer", [True, False])
async def test_monitor_keeps_selected_price_and_completed_bar_provenance_atomic(
    account_is_newer: bool,
) -> None:
    """A newer account mark must never become the old completed bar's close."""
    from ati_shared_sdk.common.exit_protection import ProtectionBar

    settings = RiskServiceSettings(price_ticker_stale_seconds=60, price_account_stale_seconds=60)
    store = RiskStateStore()
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)
    captured = []

    async def capture(context, **_):
        captured.append(context)
        return ()

    service.evaluate_position = capture
    now = datetime.now(timezone.utc)
    bar_end = now - timedelta(seconds=5)
    account_time = now if account_is_newer else now - timedelta(seconds=10)
    position = PositionState(symbol="MNQ", quantity=1, avg_cost=100)
    price = PriceState(
        symbol="MNQ", latest_price=101, close=101, open=100, high=102, low=99,
        volume=10, average_volume=8, timestamp=bar_end, bar_timestamp=bar_end,
        bar_start_timestamp=bar_end - timedelta(minutes=1), bar_end_timestamp=bar_end,
        timeframe="1m", is_bar_close=True, latest_price_source="bar_close",
        account_price=110, account_timestamp=account_time,
    )
    await monitor._evaluate_position(position, price)
    context = captured[0]
    if account_is_newer:
        assert context.market_price == 110  # Outside the retained bar's high.
        assert context.market_timestamp == account_time
        assert context.is_bar_close is False
        assert context.confirmed_timeframes == ()
        assert context.market_timeframe is None
        assert context.market_bar_start is None
        assert context.market_bar_end is None
        assert context.market_open is context.market_high is context.market_low is None
        assert context.market_volume is context.market_average_volume is None
    else:
        assert context.market_price == 101
        assert context.market_timestamp == bar_end
        assert context.is_bar_close is True
        assert context.confirmed_timeframes == ("1m",)
        assert context.market_bar_start == price.bar_start_timestamp
        assert context.market_bar_end == bar_end
        assert context.market_volume == 10
        ProtectionBar(key=bar_end.isoformat(), open=context.market_open,
                      high=context.market_high, low=context.market_low,
                      close=context.market_price)


@pytest.mark.asyncio
async def test_monitor_scales_completed_bar_ohlc_with_selected_close() -> None:
    from ati_shared_sdk.common.exit_protection import ProtectionBar

    settings = RiskServiceSettings(price_ticker_stale_seconds=60)
    store = RiskStateStore()
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)
    captured = []

    async def capture(context, **_):
        captured.append(context)
        return ()

    service.evaluate_position = capture
    now = datetime.now(timezone.utc)
    position = PositionState(symbol="MNQ", quantity=1, avg_cost=30490, price_scale=1000)
    price = PriceState(symbol="MNQ", latest_price=30.489, close=30.489,
                       open=30.488, high=30.491, low=30.487,
                       timestamp=now, bar_timestamp=now, is_bar_close=True,
                       timeframe="1m", latest_price_source="bar_close")
    await monitor._evaluate_position(position, price)
    context = captured[0]
    assert context.market_price == pytest.approx(30489)
    assert context.market_high == pytest.approx(30491)
    assert context.market_low == pytest.approx(30487)
    assert context.market_open == pytest.approx(30488)
    ProtectionBar(key=now.isoformat(), open=context.market_open,
                  high=context.market_high, low=context.market_low,
                  close=context.market_price)


@pytest.mark.asyncio
async def test_monitor_tick_does_not_replay_cached_bar_metadata() -> None:
    settings = RiskServiceSettings(price_ticker_stale_seconds=60)
    store = RiskStateStore()
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)
    captured = []

    async def capture(context, **_):
        captured.append(context)
        return ()

    service.evaluate_position = capture
    now = datetime.now(timezone.utc)
    old_bar = now - timedelta(minutes=1)
    position = PositionState(symbol="MNQ", quantity=1, avg_cost=100)
    price = PriceState(symbol="MNQ", latest_price=110, timestamp=now,
                       open=100, high=102, low=99, volume=10,
                       bar_timestamp=old_bar, bar_end_timestamp=old_bar,
                       timeframe="1m", is_bar_close=False)
    await monitor._evaluate_position(position, price)
    context = captured[0]
    assert context.market_price == 110
    assert context.market_timestamp == now
    assert context.is_bar_close is False
    assert context.confirmed_timeframes == ()
    assert context.market_timeframe is None
    assert context.market_bar_start is context.market_bar_end is None
    assert context.market_open is context.market_high is context.market_low is None
    assert context.market_volume is None
