from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.market_data.bootstrap import SubscriptionEnsureResult
from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor


def test_strategy_exit_atr_rules_request_default_5m_bar_subscription() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    targets = service._collect_rule_subscription_targets()

    assert targets == {
        ("MNQ", "bar_5m"): {"mnq:strategy_exit"},
    }


@pytest.mark.asyncio
async def test_exit_engine_summary_does_not_seed_missing_atr() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24400.0,
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 24448.0})

    service = RiskService(RiskServiceSettings(), state_store=store)
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )

    async def forbidden_seed_atr(**_kwargs: object) -> float | None:
        raise AssertionError("exit_engine_summary must not seed ATR synchronously")

    service.seed_atr = forbidden_seed_atr  # type: ignore[method-assign]

    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["atr_value"] is None
    assert runtime["atr_timeframe"] == "5m"
    assert runtime["stop_loss_price"] is None
    assert runtime["take_profit_price"] is None


@pytest.mark.asyncio
async def test_exit_engine_summary_keeps_intraday_atr_separate_from_daily_atr() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24400.0,
                }
            ]
        }
    )
    await store.update_price({"symbol": "MNQ", "last": 24448.0})
    store._atr_values["MNQ"] = {"5m": 25.75}  # noqa: SLF001

    service = RiskService(RiskServiceSettings(), state_store=store)
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr","atr_timeframe":"5m"}',
        )
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["atr_value"] == pytest.approx(25.75)
    assert runtime["atr_timeframe"] == "5m"
    assert runtime["daily_atr"] is None

    store._atr_values["MNQ"]["1d"] = 80.25  # noqa: SLF001
    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["atr_value"] == pytest.approx(25.75)
    assert runtime["daily_atr"] == pytest.approx(80.25)


@pytest.mark.asyncio
async def test_daily_atr_is_computed_from_bar_history_and_persisted() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_price({"symbol": "MNQ", "last": 24448.0})
    await store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24400.0,
                }
            ]
        }
    )
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(15):
        close = previous_close + 8.0
        bars.append(
            {
                "timestamp": (start + timedelta(days=index)).isoformat(),
                "high": close + 6.0,
                "low": close - 4.0,
                "close": close,
            }
        )
        previous_close = close

    atr = await store.update_daily_atr_from_bars("MNQ", bars)

    seed = (10 + 13 * 14) / 14
    expected = (seed * 13 + 14) / 14
    assert atr == pytest.approx(expected)
    price = await store.get_price("MNQ")
    position = await store.get_position("MNQ")
    assert price is not None and price.daily_atr == pytest.approx(expected)
    assert position is not None and position.daily_atr == pytest.approx(expected)

    await store.update_price({"symbol": "MNQ", "last": 24449.0})
    refreshed = await store.get_price("MNQ")

    assert refreshed is not None and refreshed.daily_atr == pytest.approx(expected)


@pytest.mark.asyncio
async def test_bar_1d_payload_updates_daily_atr() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_price({"symbol": "MNQ", "last": 24500.0})
    monitor = RiskDataMonitor(
        RiskServiceSettings(),
        RiskService(RiskServiceSettings(), state_store=store),
        pubsub=None,  # type: ignore[arg-type]
        state_store=store,
    )
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars = []
    previous_close = 24000.0
    for index in range(15):
        close = previous_close + 8.0
        bars.append(
            {
                "timestamp": (start + timedelta(days=index)).isoformat(),
                "high": close + 6.0,
                "low": close - 4.0,
                "close": close,
            }
        )
        previous_close = close

    symbol = await monitor._update_daily_atr(
        {
            "symbol": "MNQ",
            "timeframe": "bar_1d",
            "interval": "1d",
            "bars": bars,
        }
    )

    assert symbol == "MNQ"
    price = await store.get_price("MNQ")
    assert price is not None and price.daily_atr is not None and price.daily_atr > 0.0


@pytest.mark.asyncio
async def test_intraday_atr_ignores_prev_close_gap_across_large_time_break() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    start = datetime(2026, 2, 1, 14, 0, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    close = 28900.0
    for index in range(14):
        close += 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    bars.append(
        {
            "timestamp": (start + timedelta(hours=10)).isoformat(),
            "high": 29105.0,
            "low": 29095.0,
            "close": 29100.0,
        }
    )

    atr = await store.update_atr_from_bars(
        "MNQ",
        bars,
        source_timeframe="5m",
        target_timeframe="5m",
    )

    assert atr == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_daily_atr_keeps_gap_component_between_sessions() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    close = 28900.0
    for index in range(14):
        close += 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(days=index)).isoformat(),
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    bars.append(
        {
            "timestamp": (start + timedelta(days=14)).isoformat(),
            "high": 29105.0,
            "low": 29095.0,
            "close": 29100.0,
        }
    )

    atr = await store.update_atr_from_bars(
        "MNQ",
        bars,
        source_timeframe="1d",
        target_timeframe="1d",
    )

    # The first 14 bars seed ATR, and the next closed bar applies Wilder smoothing.
    expected = ((13 * 10.0) + (29105.0 - bars[-2]["close"])) / 14.0
    assert atr == pytest.approx(expected)


@pytest.mark.asyncio
async def test_atr_requires_full_period_and_smooths_only_closed_bars() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars = [
        {"timestamp": start + timedelta(minutes=5 * index), "high": 105.0,
         "low": 95.0, "close": 100.0}
        for index in range(5)
    ]
    bars[3]["high"] = 115.0
    bars[4].update(high=500.0, is_closed=False)

    async def update(items):
        return await store.update_atr_from_bars("MNQ", items, source_timeframe="5m", lookback=3)

    assert await update(bars[:2]) is None
    assert await update(bars[2:]) == pytest.approx(40 / 3)
    assert await update([{**bars[4], "high": 105.0, "is_closed": True}]) == pytest.approx(110 / 9)


@pytest.mark.asyncio
async def test_monitor_recovers_stale_position_snapshot_before_evaluation() -> None:
    store = RiskStateStore(position_epsilon=1e-6)
    updated_at = datetime.now(timezone.utc) - timedelta(seconds=45)
    await store.update_positions(
        {
            "updated_at": updated_at.isoformat(),
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24400.0,
                    "local_symbol": "MNQU6",
                    "contract_id": 793356225,
                }
            ],
        }
    )
    service = RiskService(
        RiskServiceSettings(position_snapshot_stale_seconds=15.0),
        state_store=store,
    )
    monitor = RiskDataMonitor(
        RiskServiceSettings(position_snapshot_stale_seconds=15.0),
        service,
        pubsub=None,  # type: ignore[arg-type]
        state_store=store,
    )
    evaluated: list[str] = []

    class _AccountClient:
        async def fetch_positions(self, *, refresh: bool = False) -> dict[str, object]:
            assert refresh is True
            now = datetime.now(timezone.utc)
            return {
                "updated_at": now.isoformat(),
                "positions": [
                    {
                        "symbol": "MNQ",
                        "position": 1,
                        "avg_cost": 24400.0,
                        "mark_price": 24448.0,
                        "updated_at": now.isoformat(),
                        "market_price_updated_at": now.isoformat(),
                        "local_symbol": "MNQU6",
                        "contract_id": 793356225,
                    }
                ],
            }

    async def _capture_evaluate(context, **_) -> tuple[object, ...]:
        evaluated.append(context.symbol)
        return tuple()

    service.set_account_client(_AccountClient())
    service.evaluate_position = _capture_evaluate  # type: ignore[method-assign]
    position = await store.get_position(
        "MNQ",
        local_symbol="MNQU6",
        contract_id=793356225,
    )

    assert position is not None
    await monitor._evaluate_position(position, None)

    assert evaluated == ["MNQ"]


@pytest.mark.asyncio
async def test_subscription_sync_seeds_daily_atr_from_historical_bars() -> None:
    class _FakeMarketDataHelper:
        def __init__(self, bars: list[dict[str, object]]) -> None:
            self._bars = bars
            self.ensure_calls: list[tuple[str, str | None]] = []
            self.fetch_calls: list[tuple[str, str | None]] = []

        async def ensure_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            throttles: object = None,
            *,
            source: str,
            streams: object,
            bar_duration: str | None = None,
            metadata: object = None,
            force_restart: bool = False,
        ) -> SubscriptionEnsureResult:
            self.ensure_calls.append((symbol, timeframe))
            if timeframe is None:
                assert streams == {"latest_price"}
                assert bar_duration is None
                return SubscriptionEnsureResult(
                    success=True,
                    subscription_id="mnq-latest-price",
                    attempts=1,
                    enabled_streams=frozenset({"latest_price"}),
                )
            assert streams == {"bar"}
            assert bar_duration == "1 D"
            return SubscriptionEnsureResult(
                success=True,
                subscription_id="mnq-bar-1d",
                attempts=1,
                enabled_streams=frozenset({"bar"}),
                historical_bars=list(self._bars),
                )

        async def list_subscriptions(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    subscription_id="MNQ",
                    symbol="MNQ",
                    timeframe=None,
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "risk-service"}],
                    bar_subscribers=[],
                    historical_bars=[],
                ),
                SimpleNamespace(
                    subscription_id="MNQ|bar_5m",
                    symbol="MNQ",
                    timeframe="bar_5m",
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[],
                    bar_subscribers=[{"owner_id": "risk-service"}],
                    historical_bars=[],
                ),
            ]

        async def fetch_historical(
            self,
            *,
            symbol: str,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
            source: str | None = None,
            force_ib: bool | None = None,
        ) -> SimpleNamespace:
            self.fetch_calls.append((symbol, timeframe))
            return SimpleNamespace(items=list(self._bars))

    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(80):
        close = previous_close + 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(minutes=index)).isoformat(),
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
            }
        )
        previous_close = close

    helper = _FakeMarketDataHelper(bars)
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    await store.update_price({"symbol": "MNQ", "last": 24500.0})
    service = RiskService(RiskServiceSettings(), state_store=store)
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    synced = await service.refresh_market_data_subscriptions()

    assert synced is True
    assert helper.ensure_calls == [("MNQ", None), ("MNQ", "bar_5m")]
    assert helper.fetch_calls == []
    assert await store.get_atr("MNQ", "5m") is not None


@pytest.mark.asyncio
async def test_subscription_sync_seeds_daily_atr_from_live_subscription_cache() -> None:
    class _FakeMarketDataHelper:
        def __init__(self, bars: list[dict[str, object]]) -> None:
            self._bars = bars
            self.ensure_calls: list[tuple[str, str | None]] = []
            self.fetch_calls: int = 0
            self.list_calls: int = 0

        async def ensure_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            throttles: object = None,
            *,
            source: str,
            streams: object,
            bar_duration: str | None = None,
            metadata: object = None,
            force_restart: bool = False,
        ) -> SubscriptionEnsureResult:
            self.ensure_calls.append((symbol, timeframe))
            if timeframe is None:
                assert streams == {"latest_price"}
                assert bar_duration is None
                return SubscriptionEnsureResult(
                    success=True,
                    subscription_id="mnq-latest-price",
                    attempts=1,
                    enabled_streams=frozenset({"latest_price"}),
                )
            assert streams == {"bar"}
            assert bar_duration == "1 D"
            return SubscriptionEnsureResult(
                success=True,
                subscription_id="mnq-bar-1d",
                attempts=1,
                enabled_streams=frozenset({"bar"}),
            )

        async def list_subscriptions(self) -> list[SimpleNamespace]:
            self.list_calls += 1
            return [
                SimpleNamespace(
                    subscription_id="MNQ",
                    symbol="MNQ",
                    timeframe=None,
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[{"owner_id": "risk-service"}],
                    bar_subscribers=[],
                    historical_bars=[],
                ),
                SimpleNamespace(
                    subscription_id="MNQ|bar_5m",
                    symbol="MNQ",
                    timeframe="bar_5m",
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[],
                    bar_subscribers=[{"owner_id": "risk-service"}],
                    historical_bars=list(self._bars),
                )
            ]

        async def fetch_historical(self, **_: object) -> SimpleNamespace:
            self.fetch_calls += 1
            return SimpleNamespace(items=[])

    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(80):
        close = previous_close + 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(minutes=index)).isoformat(),
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
            }
        )
        previous_close = close

    helper = _FakeMarketDataHelper(bars)
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions(
        {"positions": [{"symbol": "MNQ", "position": 1, "avg_cost": 24400.0}]}
    )
    await store.update_price({"symbol": "MNQ", "last": 24500.0})
    service = RiskService(RiskServiceSettings(), state_store=store)
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    synced = await service.refresh_market_data_subscriptions()

    assert synced is True
    assert helper.ensure_calls == [("MNQ", None), ("MNQ", "bar_5m")]
    assert helper.list_calls >= 1
    assert helper.fetch_calls == 0
    assert await store.get_atr("MNQ", "5m") is not None


@pytest.mark.asyncio
async def test_subscription_sync_does_not_refetch_historical_when_atr_is_cached() -> None:
    class _FakeMarketDataHelper:
        def __init__(self, bars: list[dict[str, object]]) -> None:
            self._bars = bars
            self.ensure_calls: int = 0
            self.fetch_calls: int = 0

        async def ensure_subscription(
            self,
            owner_id: str,
            symbol: str,
            timeframe: str | None,
            throttles: object = None,
            *,
            source: str,
            streams: object,
            bar_duration: str | None = None,
            metadata: object = None,
            force_restart: bool = False,
        ) -> SimpleNamespace:
            self.ensure_calls += 1
            return SimpleNamespace(
                success=True,
                symbol_state="active",
                subscribers=[{"owner_id": owner_id}],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[{"owner_id": owner_id}] if timeframe else [],
                historical_bars=[],
            )

        async def list_subscriptions(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    subscription_id="MNQ|bar_5m",
                    symbol="MNQ",
                    timeframe="bar_5m",
                    subscribers=[{"owner_id": "risk-service"}],
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    latest_price_subscribers=[],
                    bar_subscribers=[{"owner_id": "risk-service"}],
                    historical_bars=[],
                )
            ]

        async def fetch_historical(self, **_: object) -> SimpleNamespace:
            self.fetch_calls += 1
            return SimpleNamespace(items=list(self._bars))

    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(80):
        close = previous_close + 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(minutes=index)).isoformat(),
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
            }
        )
        previous_close = close

    helper = _FakeMarketDataHelper(bars)
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(RiskServiceSettings(), state_store=store)
    service._market_data_subscription_open = lambda _symbol, _now=None: (True, None)  # type: ignore[method-assign]
    service.configure_market_data_helper(helper, owner_id="risk-service")
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.fetch_calls == 1
    assert await store.get_atr("MNQ", "5m") is not None

    assert await service.refresh_market_data_subscriptions() is True
    assert helper.fetch_calls == 1


@pytest.mark.asyncio
async def test_bar_5m_payload_backfills_5m_atr_from_live_subscription_cache() -> None:
    class _FakeMarketDataHelper:
        def __init__(self, bars: list[dict[str, object]]) -> None:
            self._bars = bars

        async def list_subscriptions(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    subscription_id="MNQ|bar_5m",
                    historical_bars=list(self._bars),
                )
            ]

        async def fetch_historical(self, **_: object) -> SimpleNamespace:
            return SimpleNamespace(items=[])

    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    previous_close = 24000.0
    for index in range(80):
        close = previous_close + 1.0
        bars.append(
            {
                "timestamp": (start + timedelta(minutes=index)).isoformat(),
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
            }
        )
        previous_close = close

    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_price({"symbol": "MNQ", "last": 24500.0})
    service = RiskService(RiskServiceSettings(), state_store=store)
    service.configure_market_data_helper(_FakeMarketDataHelper(bars), owner_id="risk-service")
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr"}',
        )
    )
    monitor = RiskDataMonitor(
        RiskServiceSettings(),
        service,
        pubsub=None,  # type: ignore[arg-type]
        state_store=store,
    )

    symbol = await monitor._update_daily_atr(
        {
            "symbol": "MNQ",
            "timeframe": "bar_5m",
            "bar": {
                "timestamp": datetime(2026, 3, 4, tzinfo=timezone.utc).isoformat(),
                "high": 24601.0,
                "low": 24599.0,
                "close": 24600.0,
            },
        }
    )

    assert symbol == "MNQ"
    assert await store.get_atr("MNQ", "5m") is not None
