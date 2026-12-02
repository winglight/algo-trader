from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from src.account.config import AccountServiceSettings
from src.account.service import (
    AccountDataService,
    AccountSnapshot,
    PositionSnapshot,
    _account_snapshots_from_summary,
)
from ati_shared_sdk.common.market_data.bootstrap import SubscriptionEnsureResult
from ati_shared_sdk.common.broker.dto import AccountSummaryItem, PositionItem
from ati_shared_sdk.queue_manager.queue import TaskQueue
from ati_shared_sdk.queue_manager.settings import QueueSettings


def test_account_snapshot_does_not_merge_multiple_accounts() -> None:
    snapshot = AccountSnapshot.from_summary(
        [
            AccountSummaryItem("okx-demo", "NetLiquidation", "70000", "USD"),
            AccountSummaryItem("okx-demo", "TotalCashValue", "70000", "USD"),
            AccountSummaryItem(
                "okx-demo-perpetual",
                "NetLiquidation",
                "5000",
                "USDT",
            ),
        ]
    )

    assert snapshot.account == "okx-demo"
    assert snapshot.currency == "USD"
    assert snapshot.metrics["NetLiquidation"] == 70000
    assert snapshot.metrics["TotalCashValue"] == 70000


def test_account_summary_partitions_multiple_accounts() -> None:
    snapshots = _account_snapshots_from_summary(
        [
            AccountSummaryItem("okx-demo", "NetLiquidation", "70000", "USD"),
            AccountSummaryItem(
                "okx-demo-perpetual",
                "NetLiquidation",
                "5000",
                "USDT",
            ),
        ]
    )

    assert [snapshot.account for snapshot in snapshots] == [
        "okx-demo",
        "okx-demo-perpetual",
    ]
    assert snapshots[0].metrics == {"NetLiquidation": 70000.0}
    assert snapshots[1].metrics == {"NetLiquidation": 5000.0}


class _SlowPnlClient:
    def __init__(self) -> None:
        self.seen_timeout: float | None = None

    async def get_account_summary(self) -> list[AccountSummaryItem]:
        return [
            AccountSummaryItem(
                account="DU123456",
                tag="NetLiquidation",
                value="100000",
                currency="USD",
            )
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        self.seen_timeout = timeout
        await asyncio.sleep(0)
        return None

    async def get_positions(self) -> list[PositionItem]:
        return [
            PositionItem(
                account="DU123456",
                contract_id=1,
                symbol="MES",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=5000.0,
            )
        ]


class _SlowSummaryClient:
    def __init__(self) -> None:
        self.summary_calls = 0

    async def get_account_summary(self) -> list[AccountSummaryItem]:
        self.summary_calls += 1
        await asyncio.sleep(1.0)
        return [
            AccountSummaryItem(
                account="DU123456",
                tag="NetLiquidation",
                value="100000",
                currency="USD",
            )
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        return None

    async def get_positions(self) -> list[PositionItem]:
        return [
            PositionItem(
                account="DU123456",
                contract_id=1,
                symbol="MES",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=5000.0,
            )
        ]


class _SlowPositionsClient:
    async def get_account_summary(self) -> list[AccountSummaryItem]:
        return [
            AccountSummaryItem(
                account="DU123456",
                tag="NetLiquidation",
                value="100000",
                currency="USD",
            )
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        return None

    async def get_positions(self) -> list[PositionItem]:
        await asyncio.sleep(1.0)
        return [
            PositionItem(
                account="DU123456",
                contract_id=1,
                symbol="MES",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=5000.0,
            )
        ]


class _SlowEverythingClient:
    async def get_account_summary(self) -> list[AccountSummaryItem]:
        await asyncio.sleep(1.0)
        return [
            AccountSummaryItem(
                account="DU123456",
                tag="NetLiquidation",
                value="100000",
                currency="USD",
            )
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        return None

    async def get_positions(self) -> list[PositionItem]:
        await asyncio.sleep(1.0)
        return [
            PositionItem(
                account="DU123456",
                contract_id=1,
                symbol="MES",
                sec_type="FUT",
                exchange="CME",
                currency="USD",
                position=1.0,
                avg_cost=5000.0,
            )
        ]


class _RetryingMarketDataHelper:
    def __init__(self) -> None:
        self.ensure_calls = 0
        self.release_calls = 0

    async def ensure_subscription(self, *args, **kwargs) -> SubscriptionEnsureResult:
        self.ensure_calls += 1
        if self.ensure_calls == 1:
            return SubscriptionEnsureResult(
                success=False,
                subscription_id=None,
                attempts=1,
                error=RuntimeError("Market data service is not ready"),
            )
        return SubscriptionEnsureResult(
            success=True,
            subscription_id="latest-price-mes",
            attempts=self.ensure_calls,
            enabled_streams=frozenset({"latest_price"}),
            latest_price_subscribers=[{"channel": "market.price.latest-MES"}],
        )

    async def release_subscription(self, *args, **kwargs) -> None:
        self.release_calls += 1


class _AlwaysReadyMarketDataHelper:
    def __init__(self) -> None:
        self.ensure_calls = 0
        self.release_calls = 0
        self.fetch_price_calls = 0
        self.ensure_requests: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def ensure_subscription(self, *args, **kwargs) -> SubscriptionEnsureResult:
        self.ensure_calls += 1
        self.ensure_requests.append((args, dict(kwargs)))
        return SubscriptionEnsureResult(
            success=True,
            subscription_id="latest-price-spy",
            attempts=1,
            enabled_streams=frozenset({"latest_price"}),
            latest_price_subscribers=[{"channel": "market.price.latest-SPY"}],
        )

    async def release_subscription(self, *args, **kwargs) -> None:
        self.release_calls += 1

    async def fetch_latest_price(self, **kwargs) -> dict[str, object]:
        self.fetch_price_calls += 1
        return {
            "subscription_id": kwargs.get("subscription_id") or kwargs["symbol"],
            "symbol": kwargs["symbol"],
            "contract_id": 1,
            "price": 5050.25,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }


class _CapturingPubSub:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, payload: dict[str, object]) -> int:
        self.messages.append((channel, payload))
        return 1


def test_refresh_does_not_let_slow_pnl_block_account_updates() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            snapshot_timeout=0.5,
            allow_degraded_mode=False,
        )
        service = AccountDataService(settings, ib_client_factory=None)
        client = _SlowPnlClient()
        service._ib_client = client  # type: ignore[assignment]

        account, positions = await service.refresh()

        assert account.account == "DU123456"
        assert account.metrics["NetLiquidation"] == 100000.0
        assert "RealizedPnL" not in account.metrics
        assert len(positions) == 1
        assert positions[0].symbol == "MES"
        assert client.seen_timeout is not None
        assert client.seen_timeout < settings.snapshot_timeout

    asyncio.run(_run())


def test_account_pnl_keeps_native_realized_sample_time_across_equity_pushes() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        client = _SlowPnlClient()
        client.get_account_pnl = AsyncMock(return_value={'DailyPnL': -17.38, 'RealizedPnL': 0, 'UnrealizedPnL': 213.37})
        service._ib_client = client
        account, _ = await service.refresh()
        first = account.to_dict()
        assert first['metrics']['DailyPnL'] == -17.38
        assert first['daily_pnl_observed_at'] == first['updated_at']
        assert 'RealizedPnLToday' not in first['metrics']
        assert 'realized_pnl_observed_at' not in first
        try:
            await service._handle_ib_account_update([
                AccountSummaryItem('DU123456', 'DailyPnL', '-445.13', 'USD'),
                AccountSummaryItem('DU123456', 'RealizedPnLToday', '0', 'USD'),
            ])
            pnl_update, _ = await service._cache.get()
            assert pnl_update.metrics['DailyPnL'] == -445.13
            assert pnl_update.metrics['RealizedPnLToday'] == 0
            assert pnl_update.daily_pnl_observed_at == pnl_update.updated_at
            assert pnl_update.realized_pnl_observed_at == pnl_update.updated_at
            await service._handle_ib_account_update([AccountSummaryItem('DU123456', 'NetLiquidation', '99000', 'USD')])
            equity_update, _ = await service._cache.get()
            assert equity_update.metrics['DailyPnL'] == -445.13
            assert equity_update.metrics['RealizedPnLToday'] == 0
            assert equity_update.daily_pnl_observed_at == pnl_update.daily_pnl_observed_at
            assert equity_update.realized_pnl_observed_at == pnl_update.realized_pnl_observed_at
        finally:
            await service.shutdown()

    asyncio.run(_run())


def test_ticker_update_publishes_latest_account_and_positions_immediately() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            market_data_ticker_throttle_seconds=0.0,
        )
        service = AccountDataService(settings, ib_client_factory=None)

        published: list[tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]] = []

        async def _capture_publish(
            account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
        ) -> None:
            published.append((account, positions))

        service._publish_position_prices = _capture_publish  # type: ignore[method-assign]

        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"UnrealizedPnL": 0.0},
            updated_at=AccountSnapshot.from_summary([]).updated_at,
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=5000.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        await service._cache.update(account, (position,))
        async with service._price_state_lock:
            service._positions_by_symbol = {"MES": (position,)}

        await service._apply_price_update("MES", {"price": 5005.0, "contract_id": 1})

        assert published
        published_account, published_positions = published[-1]
        assert published_positions[0].mark_price == 5005.0
        assert published_positions[0].unrealized_pnl == 25.0
        assert published_account.account == "DU123456"

    asyncio.run(_run())


def test_ticker_publish_keeps_multi_account_prices_partitioned() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(market_data_ticker_throttle_seconds=0.0),
            ib_client_factory=None,
        )
        spot = AccountSnapshot.from_summary(
            [AccountSummaryItem("okx-demo", "NetLiquidation", "70000", "USD")]
        )
        perpetual = AccountSnapshot.from_summary(
            [
                AccountSummaryItem(
                    "okx-demo-perpetual",
                    "NetLiquidation",
                    "5000",
                    "USDT",
                )
            ]
        )
        spot_position = PositionSnapshot(
            account=spot.account,
            contract_id=None,
            symbol="BTC/USDT",
            sec_type="CRYPTO_SPOT",
            exchange="OKX",
            currency="USDT",
            position=1.0,
            avg_cost=63000.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        perpetual_position = PositionSnapshot(
            account=perpetual.account,
            contract_id=None,
            symbol="BTC/USDT:USDT",
            sec_type="CRYPTO_PERPETUAL",
            exchange="OKX",
            currency="USDT",
            position=0.01,
            avg_cost=63000.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        service._account_snapshots_by_id = {
            spot.account: spot,
            perpetual.account: perpetual,
        }
        service._positions_by_account = {
            spot.account: (spot_position,),
            perpetual.account: (perpetual_position,),
        }
        await service._cache.update(spot, (spot_position,))

        published: list[tuple[str, tuple[str, ...]]] = []

        async def _capture_publish(
            account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
        ) -> None:
            published.append(
                (account.account, tuple(item.account for item in positions))
            )

        service._publish_position_prices = _capture_publish  # type: ignore[method-assign]
        await service._publish_cached_snapshot_on_ticker_update()

        assert published == [
            ("okx-demo", ("okx-demo",)),
            ("okx-demo-perpetual", ("okx-demo-perpetual",)),
        ]

    asyncio.run(_run())


def test_account_startup_does_not_block_on_ib_warmup() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(publish_on_startup=False)
        service = AccountDataService(settings, ib_client_factory=lambda: None)

        warmup_started = asyncio.Event()
        release_warmup = asyncio.Event()

        async def _fake_try_connect_ib() -> bool:
            warmup_started.set()
            await release_warmup.wait()
            return True

        service._try_connect_ib = _fake_try_connect_ib  # type: ignore[method-assign]

        await asyncio.wait_for(service.startup(), timeout=0.2)

        assert warmup_started.is_set()
        startup_task = service._ib_startup_task
        assert startup_task is not None
        assert not startup_task.done()

        release_warmup.set()
        await asyncio.wait_for(startup_task, timeout=0.2)
        assert service._ib_startup_task is None

    asyncio.run(_run())


def test_account_market_data_subscription_skips_when_market_is_closed() -> None:
    async def _run() -> None:
        helper = _RetryingMarketDataHelper()
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        service.configure_market_data_helper(helper, owner_id="account-service")
        service._market_data_subscription_open = lambda *_args, **_kwargs: (False, None)  # type: ignore[method-assign]
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="SPY",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            position=1.0,
            avg_cost=500.0,
            price_scale=1.0,
            price_scale_source="test",
        )

        await service._sync_market_data_subscriptions({"SPY": (position,)})

        assert helper.ensure_calls == 0

    asyncio.run(_run())


def test_crypto_account_market_data_is_open_on_weekends() -> None:
    service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
    sunday = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)

    for sec_type, symbol in (
        ("CRYPTO_SPOT", "BTC/USDT"),
        ("CRYPTO_PERPETUAL", "BTC/USDT:USDT"),
    ):
        position = PositionSnapshot(
            account="okx-demo",
            contract_id=None,
            symbol=symbol,
            sec_type=sec_type,
            exchange="OKX",
            currency="USDT",
            position=1.0,
            avg_cost=0.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        assert service._market_data_subscription_open(
            symbol,
            (position,),
            now=sunday,
        ) == (True, None)


def test_account_releases_latest_price_subscription_when_market_closes() -> None:
    async def _run() -> None:
        helper = _AlwaysReadyMarketDataHelper()
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        service.configure_market_data_helper(helper, owner_id="account-service")
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="SPY",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            position=1.0,
            avg_cost=500.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        service._market_data_subscription_open = lambda *_args, **_kwargs: (True, None)  # type: ignore[method-assign]

        await service._sync_market_data_subscriptions({"SPY": (position,)})
        assert helper.ensure_calls == 1
        assert helper.ensure_requests[-1][1]["streams"] == ("latest_price",)
        assert service.get_market_data_subscriptions()["count"] == 1

        service._market_data_subscription_open = lambda *_args, **_kwargs: (False, None)  # type: ignore[method-assign]
        await service._sync_market_data_subscriptions({"SPY": (position,)})

        assert helper.ensure_calls == 1
        assert helper.release_calls == 1
        assert service.get_market_data_subscriptions()["count"] == 0

    asyncio.run(_run())


def test_account_subscription_recovery_is_driven_by_price_staleness() -> None:
    async def _run() -> None:
        helper = _AlwaysReadyMarketDataHelper()
        service = AccountDataService(
            AccountServiceSettings(market_data_stale_after_seconds=0.1),
            ib_client_factory=None,
        )
        service.configure_market_data_helper(helper, owner_id="account-service")
        service._market_data_subscription_open = lambda *_args, **_kwargs: (True, None)  # type: ignore[method-assign]
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=0.0,
            avg_cost=0.0,
            price_scale=1.0,
            price_scale_source="test",
            local_symbol="MNQU6",
        )

        await service._sync_price_state((position,))
        assert helper.ensure_calls == 1
        service._start_market_data_resync_loop()

        for price in (5000.0, 5000.25, 5000.5, 5000.75):
            await service._apply_price_update(
                "MNQ",
                {
                    "symbol": "MNQ",
                    "contract_id": 1,
                    "local_symbol": "MNQU6",
                    "price": price,
                },
            )
            await asyncio.sleep(0.04)

        assert helper.ensure_calls == 1

        await asyncio.sleep(0.14)

        assert helper.ensure_calls == 2
        assert helper.ensure_requests[-1][1]["replay_cached_request"] is True
        await service.shutdown()

    asyncio.run(_run())


def test_explicit_position_refresh_forces_one_latest_price_snapshot() -> None:
    async def _run() -> None:
        helper = _AlwaysReadyMarketDataHelper()
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        service.configure_market_data_helper(helper, owner_id="account-service")
        service._market_data_subscription_open = lambda *_args, **_kwargs: (True, None)  # type: ignore[method-assign]
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=0.0,
            avg_cost=0.0,
            price_scale=1.0,
            price_scale_source="test",
        )

        positions = await service._apply_position_snapshot(
            account,
            (position,),
            refresh_stale_tickers=True,
            publish=False,
        )

        assert helper.fetch_price_calls == 1
        assert positions[0].mark_price == 5050.25
        await service.shutdown()

    asyncio.run(_run())


def test_refresh_keeps_positions_fresh_when_summary_times_out() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            snapshot_timeout=0.2,
            allow_degraded_mode=False,
        )
        service = AccountDataService(settings, ib_client_factory=None)
        await service._cache.update(
            AccountSnapshot(
                account="DU123456",
                currency="USD",
                fields={"NetLiquidation": {"value": "99999", "currency": "USD"}},
                metrics={"NetLiquidation": 99999.0},
                updated_at=AccountSnapshot.from_summary([]).updated_at,
            ),
            tuple(),
        )
        service._ib_client = _SlowSummaryClient()  # type: ignore[assignment]

        account, positions = await service.refresh()

        assert account.metrics["NetLiquidation"] == 99999.0
        assert len(positions) == 1
        assert positions[0].symbol == "MES"

    asyncio.run(_run())


def test_refresh_keeps_summary_fresh_when_positions_timeout() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            snapshot_timeout=0.2,
            allow_degraded_mode=False,
        )
        service = AccountDataService(settings, ib_client_factory=None)
        cached_positions_updated_at = datetime.now(timezone.utc) - timedelta(minutes=7)
        cached_position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5001.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=cached_positions_updated_at,
        )
        await service._cache.update(
            AccountSnapshot.from_summary([]),
            (cached_position,),
        )
        service._ib_client = _SlowPositionsClient()  # type: ignore[assignment]

        account, positions = await service.refresh()

        assert account.metrics["NetLiquidation"] == 100000.0
        assert len(positions) == 1
        assert positions[0].position == 2.0
        assert positions[0].updated_at == cached_positions_updated_at
        assert account.updated_at > cached_positions_updated_at

    asyncio.run(_run())


def test_refresh_returns_cached_snapshot_when_both_calls_timeout() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            snapshot_timeout=0.2,
            allow_degraded_mode=False,
        )
        service = AccountDataService(settings, ib_client_factory=None)
        cached_account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={"NetLiquidation": {"value": "99999", "currency": "USD"}},
            metrics={"NetLiquidation": 99999.0},
            updated_at=AccountSnapshot.from_summary([]).updated_at,
        )
        cached_position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5001.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=7),
        )
        await service._cache.update(cached_account, (cached_position,))
        service._ib_client = _SlowEverythingClient()  # type: ignore[assignment]

        account, positions = await service.refresh()

        assert account.metrics["NetLiquidation"] == 99999.0
        assert len(positions) == 1
        assert positions[0].position == 2.0

    asyncio.run(_run())


def test_refresh_preserves_same_day_flat_positions_when_ib_snapshot_omits_them() -> None:
    class _CurrentOnlyClient:
        async def get_account_summary(self) -> list[AccountSummaryItem]:
            return [
                AccountSummaryItem(
                    account="DU123456",
                    tag="NetLiquidation",
                    value="100000",
                    currency="USD",
                )
            ]

        async def get_account_pnl(
            self,
            account: str | None = None,
            *,
            model_code: str | None = None,
            timeout: float = 5.0,
        ) -> dict[str, float | None] | None:
            return None

        async def get_positions(self) -> list[PositionItem]:
            return [
                PositionItem(
                    account="DU123456",
                    contract_id=1,
                    symbol="MES",
                    sec_type="FUT",
                    exchange="CME",
                    currency="USD",
                    position=2.0,
                    avg_cost=5000.0,
                )
            ]

    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        cached_account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"NetLiquidation": 100000.0},
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        cached_flat = PositionSnapshot(
            account="DU123456",
            contract_id=2,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=0.0,
            avg_cost=0.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        await service._cache.update(cached_account, (cached_flat,))
        service._ib_client = _CurrentOnlyClient()  # type: ignore[assignment]

        _account, positions = await service.refresh()

        assert len(positions) == 2
        symbols = {position.symbol: position.position for position in positions}
        assert symbols["MES"] == 2.0
        assert symbols["MNQ"] == 0.0

    asyncio.run(_run())


def test_publish_positions_uses_position_snapshot_timestamp() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        pubsub = _CapturingPubSub()
        service._pubsub = pubsub  # type: ignore[assignment]

        account_updated_at = datetime.now(timezone.utc)
        positions_updated_at = account_updated_at - timedelta(minutes=5)
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={"BrokerAdapterId": {"value": "ibkr_paper", "currency": None}},
            metrics={"NetLiquidation": 100000.0},
            updated_at=account_updated_at,
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5001.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=positions_updated_at,
        )

        await service._publish(account, (position,))

        assert len(pubsub.messages) == 3
        _, positions_payload = pubsub.messages[-2]
        assert positions_payload["updated_at"] == positions_updated_at.isoformat()
        assert positions_payload["account_updated_at"] == account_updated_at.isoformat()
        assert positions_payload["adapter_id"] == "ibkr_paper"
        assert positions_payload["positions"][0]["updated_at"] == positions_updated_at.isoformat()

    asyncio.run(_run())


def test_ib_position_push_updates_cached_positions_and_publishes_snapshot() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"NetLiquidation": 100000.0},
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        await service._cache.update(account, tuple())
        price_updated_at = datetime.now(timezone.utc) - timedelta(minutes=7)
        async with service._price_state_lock:
            service._latest_prices["conid:1"] = 5005.0
            service._latest_price_wallclock_updated_at["conid:1"] = price_updated_at

        published: list[tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]] = []

        async def _capture_publish(
            published_account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
            *,
            force: bool = False,
        ) -> None:
            published.append((published_account, positions))

        service._publish = _capture_publish  # type: ignore[method-assign]

        await service._handle_ib_position_update(
            [
                PositionItem(
                    account="DU123456",
                    contract_id=1,
                    symbol="MES",
                    sec_type="FUT",
                    exchange="CME",
                    currency="USD",
                    position=3.0,
                    avg_cost=5000.0,
                )
            ]
        )

        cached_account, cached_positions = await service._cache.get()
        assert cached_account is not None
        assert len(cached_positions) == 1
        assert cached_positions[0].position == 3.0
        assert cached_positions[0].mark_price == 5005.0
        assert cached_positions[0].market_price_updated_at == price_updated_at
        assert cached_positions[0].updated_at is not None
        assert published
        assert published[-1][1][0].position == 3.0
        assert published[-1][1][0].market_price_updated_at == price_updated_at

    asyncio.run(_run())


def test_publish_positions_includes_market_price_timestamp() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        pubsub = _CapturingPubSub()
        service._pubsub = pubsub  # type: ignore[assignment]

        account_updated_at = datetime.now(timezone.utc)
        positions_updated_at = account_updated_at - timedelta(minutes=5)
        price_updated_at = account_updated_at - timedelta(minutes=11)
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"NetLiquidation": 100000.0},
            updated_at=account_updated_at,
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5001.0,
            price_scale=1.0,
            price_scale_source="test",
            mark_price=5005.0,
            market_price=5005.0,
            market_price_updated_at=price_updated_at,
            updated_at=positions_updated_at,
        )

        await service._publish(account, (position,))

        assert len(pubsub.messages) == 3
        _, positions_payload = pubsub.messages[-2]
        _, prices_payload = pubsub.messages[-1]
        assert positions_payload["positions"][0]["market_price_updated_at"] == price_updated_at.isoformat()
        assert prices_payload["prices"][0]["contract_id"] == 1
        assert prices_payload["prices"][0]["contractId"] == 1

    asyncio.run(_run())


def test_price_update_uses_observed_at_and_matches_contract_identity() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(market_data_ticker_throttle_seconds=0.0),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"UnrealizedPnL": 0.0},
            updated_at=AccountSnapshot.from_summary([]).updated_at,
        )
        stock_position = PositionSnapshot(
            account="DU123456",
            contract_id=756733,
            symbol="SPY",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            position=50.0,
            avg_cost=750.0,
            price_scale=1.0,
            price_scale_source="test",
            local_symbol="SPY",
        )
        option_position = PositionSnapshot(
            account="DU123456",
            contract_id=998877,
            symbol="SPY",
            sec_type="OPT",
            exchange="SMART",
            currency="USD",
            position=1.0,
            avg_cost=10.0,
            price_scale=1.0,
            price_scale_source="test",
            local_symbol="SPY   260424C00520000",
        )
        await service._cache.update(account, (stock_position, option_position))
        async with service._price_state_lock:
            service._positions_by_symbol = {"SPY": (stock_position, option_position)}

        source_timestamp = datetime(2026, 6, 4, 14, 30, tzinfo=timezone.utc)
        observed_at = source_timestamp + timedelta(seconds=12)
        await service._apply_price_update(
            "SPY",
            {
                "symbol": "SPY",
                "price": 753.83,
                "contract_id": 756733,
                "local_symbol": "SPY",
                "timestamp": source_timestamp.isoformat(),
                "observed_at": observed_at.isoformat(),
            },
        )

        assert stock_position.mark_price == 753.83
        assert stock_position.market_price_updated_at == observed_at
        assert option_position.mark_price is None

    asyncio.run(_run())


def test_replayed_bar_price_keeps_source_timestamp() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(market_data_ticker_throttle_seconds=0.0),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"UnrealizedPnL": 0.0},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=793356225,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=29661.5,
            price_scale=1.0,
            price_scale_source="test",
            local_symbol="MNQU6",
        )
        await service._cache.update(account, (position,))
        async with service._price_state_lock:
            service._positions_by_symbol = {"MNQ": (position,)}

        source_timestamp = datetime(2026, 9, 4, 9, 13, 47, tzinfo=timezone.utc)
        replayed_at = datetime(2026, 9, 4, 10, 5, 5, tzinfo=timezone.utc)
        await service._apply_price_update(
            "MNQ",
            {
                "symbol": "MNQ",
                "contract_id": 793356225,
                "local_symbol": "MNQU6",
                "price": 29632.0,
                "price_source": "bar_close_5s",
                "timestamp": source_timestamp.isoformat(),
                "observed_at": replayed_at.isoformat(),
            },
        )

        assert position.market_price == 29632.0
        assert position.market_price_updated_at == source_timestamp

    asyncio.run(_run())


def test_orders_fill_event_triggers_immediate_refresh() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(fill_event_refresh_debounce_seconds=0.0),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"NetLiquidation": 100000.0},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5000.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=datetime.now(timezone.utc),
        )
        refresh_calls: list[str] = []
        published: list[tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]] = []

        async def _capture_refresh():
            refresh_calls.append("refresh")
            return account, (position,)

        async def _capture_publish(
            published_account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
            *,
            force: bool = False,
        ) -> None:
            published.append((published_account, positions))

        service._refresh_with_timeout = _capture_refresh  # type: ignore[method-assign]
        service._publish = _capture_publish  # type: ignore[method-assign]

        await service._handle_orders_fill_event({"symbol": "MES", "fill_delta": 1.0})

        assert service._orders_fill_refresh_task is not None
        await service._orders_fill_refresh_task

        assert refresh_calls == ["refresh"]
        assert len(published) == 1
        assert published[0][1][0].position == 2.0

    asyncio.run(_run())


def test_position_snapshot_publishes_before_market_data_sync_completes() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=2.0,
            avg_cost=5000.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=datetime.now(timezone.utc),
        )
        sync_started = asyncio.Event()
        release_sync = asyncio.Event()
        published = asyncio.Event()
        lifecycle: list[str] = []

        async def _blocked_sync(_positions: tuple[PositionSnapshot, ...]) -> None:
            lifecycle.append("sync")
            sync_started.set()
            await release_sync.wait()

        async def _capture_publish(
            published_account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
            *,
            force: bool = False,
        ) -> None:
            assert published_account is account
            assert positions[0].position == 2.0
            lifecycle.append("publish")
            published.set()

        service._sync_price_state = _blocked_sync  # type: ignore[method-assign]
        service._publish = _capture_publish  # type: ignore[method-assign]

        task = asyncio.create_task(
            service._apply_position_snapshot(
                account,
                (position,),
                refresh_stale_tickers=False,
                publish=True,
            )
        )
        try:
            await asyncio.wait_for(published.wait(), timeout=0.5)
            await asyncio.wait_for(sync_started.wait(), timeout=0.5)
            assert lifecycle == ["publish", "sync"]

            cached_account, cached_positions = await service._cache.get()
            assert cached_account is account
            assert cached_positions[0].position == 2.0

            assert not task.done()
        finally:
            release_sync.set()
            await task

    asyncio.run(_run())


def test_market_data_subscription_retries_only_after_an_actual_source_after_rejection() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        helper = _RetryingMarketDataHelper()
        service.configure_market_data_helper(helper, owner_id="account-service")
        service._market_data_subscription_open = lambda *_args, **_kwargs: (True, None)  # type: ignore[method-assign]

        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=5000.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        async with service._price_state_lock:
            service._positions_by_symbol = {"MES": (position,)}

        await service._sync_market_data_subscriptions({"MES": (position,)})
        assert helper.ensure_calls == 1
        assert service.get_market_data_subscriptions()['count'] == 0

        await asyncio.sleep(1.2)
        assert helper.ensure_calls == 1
        assert service.get_market_data_subscriptions()['count'] == 0
        await service._sync_price_state((position,))

        subscriptions = service.get_market_data_subscriptions()
        assert helper.ensure_calls == 2
        assert subscriptions["count"] == 1
        assert subscriptions["items"][0]["symbol"] == "MES"
        assert subscriptions["items"][0]["subscription_id"] == "latest-price-mes"

        await service.shutdown()

    asyncio.run(_run())


def test_subscribe_schedules_refresh_without_waiting_for_snapshot() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()
        published: list[tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]] = []

        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"NetLiquidation": 100000.0},
            updated_at=datetime.now(timezone.utc),
        )

        async def _slow_refresh():
            refresh_started.set()
            await release_refresh.wait()
            return account, tuple()

        async def _capture_publish(
            published_account: AccountSnapshot,
            positions: tuple[PositionSnapshot, ...],
            *,
            force: bool = False,
        ) -> None:
            published.append((published_account, positions))

        service._refresh_with_timeout = _slow_refresh  # type: ignore[method-assign]
        service._publish = _capture_publish  # type: ignore[method-assign]

        result = await asyncio.wait_for(service.subscribe(client_id="client-1"), timeout=0.2)

        assert result == {"status": "subscribed", "subscriptions": 1}
        assert service._subscribe_refresh_task is not None
        await asyncio.wait_for(refresh_started.wait(), timeout=0.2)
        assert published == []

        release_refresh.set()
        await service._subscribe_refresh_task
        assert len(published) == 1

    asyncio.run(_run())


def test_startup_starts_autonomous_scheduler_without_subscribers() -> None:
    async def _run() -> None:
        queue = TaskQueue(QueueSettings(name="account-test-startup"))
        service = AccountDataService(
            AccountServiceSettings(subscription_poll_interval=0.1),
            ib_client_factory=None,
            command_queue=queue,
        )
        publish_calls = 0

        async def _capture_publish_once() -> None:
            nonlocal publish_calls
            publish_calls += 1

        await asyncio.wait_for(service.startup(), timeout=0.2)
        assert service._scheduler is not None
        service._scheduler._publish = _capture_publish_once  # type: ignore[method-assign]
        await service._scheduler.enqueue_publish()
        await asyncio.sleep(0.15)

        assert service.is_publishing is True
        assert publish_calls >= 1
        assert service.active_subscriptions == 0

        await service.shutdown()

    asyncio.run(_run())


def test_unsubscribe_does_not_stop_autonomous_scheduler() -> None:
    async def _run() -> None:
        queue = TaskQueue(QueueSettings(name="account-test-unsubscribe"))
        service = AccountDataService(
            AccountServiceSettings(subscription_poll_interval=0.1),
            ib_client_factory=None,
            command_queue=queue,
        )
        publish_calls = 0

        async def _capture_publish_once() -> None:
            nonlocal publish_calls
            publish_calls += 1

        await asyncio.wait_for(service.startup(), timeout=0.2)
        assert service._scheduler is not None
        service._scheduler._publish = _capture_publish_once  # type: ignore[method-assign]
        await service._scheduler.enqueue_publish()
        await asyncio.wait_for(service.subscribe(client_id="client-1"), timeout=0.2)
        scheduler_loop = service._scheduler._loop_task
        assert scheduler_loop is not None
        result = await asyncio.wait_for(service.unsubscribe(client_id="client-1"), timeout=0.2)
        await asyncio.sleep(0.15)

        assert result == {"status": "unsubscribed", "subscriptions": 0}
        assert service.is_publishing is True
        assert service._scheduler.is_healthy is True
        assert service._scheduler._loop_task is scheduler_loop
        assert publish_calls >= 1

        await service.shutdown()

    asyncio.run(_run())


def test_watchdog_restarts_scheduler_when_loop_exits() -> None:
    async def _run() -> None:
        queue = TaskQueue(QueueSettings(name="account-test-watchdog"))
        service = AccountDataService(
            AccountServiceSettings(subscription_poll_interval=0.1),
            ib_client_factory=None,
            command_queue=queue,
        )
        publish_calls = 0

        async def _capture_publish_once() -> None:
            nonlocal publish_calls
            publish_calls += 1

        await asyncio.wait_for(service.startup(), timeout=0.2)
        scheduler = service._scheduler
        assert scheduler is not None
        scheduler._publish = _capture_publish_once  # type: ignore[method-assign]
        await scheduler.enqueue_publish()
        first_loop = scheduler._loop_task
        assert first_loop is not None

        first_loop.cancel()
        try:
            await first_loop
        except asyncio.CancelledError:
            pass

        await asyncio.sleep(0.25)

        assert scheduler.is_healthy is True
        assert scheduler._loop_task is not None
        assert scheduler._loop_task is not first_loop
        assert publish_calls >= 1

        await service.shutdown()

    asyncio.run(_run())


def test_latest_price_update_uses_price_contract_and_ignores_ticker_fields() -> None:
    async def _run() -> None:
        settings = AccountServiceSettings(
            market_data_ticker_throttle_seconds=0.0,
        )
        service = AccountDataService(settings, ib_client_factory=None)

        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"UnrealizedPnL": 0.0},
            updated_at=AccountSnapshot.from_summary([]).updated_at,
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MES",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=5000.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        await service._cache.update(account, (position,))
        async with service._price_state_lock:
            service._positions_by_symbol = {"MES": (position,)}

        await service._apply_price_update("MES", {"mark": 0, "last": 5003.0, "contract_id": 1})

        cached_account, cached_positions = await service._cache.get()
        assert cached_account is not None
        assert cached_positions[0].mark_price is None
        assert cached_positions[0].market_price is None
        assert cached_positions[0].unrealized_pnl is None

        observed_at = datetime(2026, 6, 22, 13, 50, tzinfo=timezone.utc)
        await service._apply_price_update(
            "MES",
            {
                "symbol": "MES",
                "price": 5003.0,
                "contract_id": 1,
                "observed_at": observed_at.isoformat(),
            },
        )

        assert cached_positions[0].mark_price == 5003.0
        assert cached_positions[0].market_price == 5003.0
        assert cached_positions[0].market_price_updated_at == observed_at
        assert cached_positions[0].unrealized_pnl == 15.0

    asyncio.run(_run())


def test_account_publisher_loop_publishes_cache_without_refreshing_broker() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(subscription_poll_interval=0.05),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=30550.0,
            price_scale=1.0,
            price_scale_source="test",
        )
        await service._cache.update(account, (position,))
        refresh_calls = 0

        async def _unexpected_refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            raise AssertionError("publisher loop must not refresh broker snapshots")

        service.refresh = _unexpected_refresh  # type: ignore[method-assign]
        service._start_publisher_loop()
        await asyncio.sleep(0.12)
        await service._stop_publisher()

        assert refresh_calls == 0

    asyncio.run(_run())


def test_account_summary_event_updates_cached_account_without_refreshing_positions() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(subscription_poll_interval=0.05),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={
                "NetLiquidation": {"value": "100000", "currency": "USD"},
                "AvailableFunds": {"value": "99000", "currency": "USD"},
            },
            metrics={"NetLiquidation": 100000.0, "AvailableFunds": 99000.0},
            updated_at=datetime.now(timezone.utc),
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=30550.0,
            price_scale=1.0,
            price_scale_source="test",
            updated_at=datetime.now(timezone.utc),
        )
        await service._cache.update(account, (position,))

        await service._handle_ib_account_update(
            [
                AccountSummaryItem(
                    account="DU123456",
                    tag="NetLiquidation",
                    value="101000",
                    currency="USD",
                )
            ]
        )

        cached_account, cached_positions = await service._cache.get()
        assert cached_account is not None
        assert cached_account.metrics["NetLiquidation"] == 101000.0
        assert cached_account.metrics["AvailableFunds"] == 99000.0
        assert cached_positions[0] is position

    asyncio.run(_run())


def test_account_summary_event_keeps_primary_rest_snapshot_account_consistent() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        spot = AccountSnapshot.from_summary(
            [AccountSummaryItem("okx-demo", "NetLiquidation", "70000", "USD")]
        )
        service._primary_account_id = spot.account
        service._account_snapshots_by_id[spot.account] = spot
        await service._cache.update(spot, tuple())

        await service._handle_ib_account_update(
            [
                AccountSummaryItem(
                    "okx-demo-perpetual",
                    "NetLiquidation",
                    "5000",
                    "USDT",
                )
            ]
        )

        cached_account, _ = await service._cache.get()
        assert cached_account is not None
        assert cached_account.account == "okx-demo"
        assert cached_account.currency == "USD"
        assert cached_account.metrics == {"NetLiquidation": 70000.0}
        perpetual = service._account_snapshots_by_id["okx-demo-perpetual"]
        assert perpetual.currency == "USDT"
        assert perpetual.metrics == {"NetLiquidation": 5000.0}

        await service.shutdown()

    asyncio.run(_run())


def test_multi_account_position_push_partitions_cache_and_publish_state() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        spot = AccountSnapshot.from_summary(
            [AccountSummaryItem("okx-demo", "NetLiquidation", "70000", "USD")]
        )
        perpetual = AccountSnapshot.from_summary(
            [
                AccountSummaryItem(
                    "okx-demo-perpetual",
                    "NetLiquidation",
                    "5000",
                    "USDT",
                )
            ]
        )
        service._primary_account_id = spot.account
        service._account_snapshots_by_id = {
            spot.account: spot,
            perpetual.account: perpetual,
        }
        await service._cache.update(spot, tuple())

        await service._handle_ib_position_update(
            [
                PositionItem(
                    account="okx-demo",
                    contract_id=None,
                    symbol="BTC/USDT",
                    sec_type="CRYPTO_SPOT",
                    exchange="OKX",
                    currency="USDT",
                    position=1.0,
                    avg_cost=63000.0,
                ),
                PositionItem(
                    account="okx-demo-perpetual",
                    contract_id=None,
                    symbol="BTC/USDT:USDT",
                    sec_type="CRYPTO_PERPETUAL",
                    exchange="OKX",
                    currency="USDT",
                    position=0.01,
                    avg_cost=63000.0,
                ),
            ]
        )

        cached_account, cached_positions = await service._cache.get()
        assert cached_account is not None
        assert cached_account.account == "okx-demo"
        assert [item.account for item in cached_positions] == ["okx-demo"]
        assert [
            item.account
            for item in service._positions_by_account["okx-demo-perpetual"]
        ] == ["okx-demo-perpetual"]
        assert set(service._positions_by_symbol) == {
            "BTC/USDT",
            "BTC/USDT:USDT",
        }

        await service.shutdown()

    asyncio.run(_run())


def test_account_summary_field_burst_publishes_one_merged_snapshot() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={},
            updated_at=datetime.now(timezone.utc),
        )
        await service._cache.update(account, tuple())
        published: list[AccountSnapshot] = []

        async def _capture_publish(
            published_account: AccountSnapshot,
            _positions: tuple[PositionSnapshot, ...],
            *,
            force: bool = False,
        ) -> None:
            published.append(published_account)

        service._publish = _capture_publish  # type: ignore[method-assign]
        try:
            await service._handle_ib_account_update(
                [
                    AccountSummaryItem(
                        account="DU123456",
                        tag="NetLiquidation",
                        value="101000",
                        currency="USD",
                    )
                ]
            )
            await service._handle_ib_account_update(
                [
                    AccountSummaryItem(
                        account="DU123456",
                        tag="AvailableFunds",
                        value="99000",
                        currency="USD",
                    )
                ]
            )

            await asyncio.sleep(0.4)

            assert len(published) == 1
            assert published[0].metrics["NetLiquidation"] == 101000.0
            assert published[0].metrics["AvailableFunds"] == 99000.0
        finally:
            await service.shutdown()

    asyncio.run(_run())


def test_latest_price_update_allows_symbol_fallback_for_single_position() -> None:
    async def _run() -> None:
        service = AccountDataService(
            AccountServiceSettings(market_data_ticker_throttle_seconds=0.0),
            ib_client_factory=None,
        )
        account = AccountSnapshot(
            account="DU123456",
            currency="USD",
            fields={},
            metrics={"UnrealizedPnL": 0.0},
            updated_at=AccountSnapshot.from_summary([]).updated_at,
        )
        position = PositionSnapshot(
            account="DU123456",
            contract_id=1,
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=1.0,
            avg_cost=30550.0,
            price_scale=1.0,
            price_scale_source="test",
            local_symbol="MNQM6",
        )
        await service._cache.update(account, (position,))
        async with service._price_state_lock:
            service._positions_by_symbol = {"MNQ": (position,)}

        await service._apply_price_update("MNQ", {"symbol": "MNQ", "price": 30558.75})

        assert position.mark_price == 30558.75
        assert position.unrealized_pnl == 17.5

    asyncio.run(_run())
