from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from src.account.config import AccountServiceSettings
from src.account.service import AccountDataService, AccountSnapshot, PositionSnapshot
from src.common.market_data.bootstrap import SubscriptionEnsureResult
from src.ib.client import AccountSummaryItem, PositionItem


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
            subscription_id="ticker-mes",
            attempts=self.ensure_calls,
            enabled_streams=frozenset({"ticker"}),
            ticker_subscribers=[{"channel": "market.ticker-MES"}],
        )

    async def release_subscription(self, *args, **kwargs) -> None:
        self.release_calls += 1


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

        before = account.updated_at
        await service._apply_price_update("MES", {"last": 5005.0})

        assert published
        published_account, published_positions = published[-1]
        assert published_positions[0].mark_price == 5005.0
        assert published_positions[0].unrealized_pnl == 25.0
        assert published_account.account == "DU123456"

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
            updated_at=positions_updated_at,
        )

        await service._publish(account, (position,))

        assert len(pubsub.messages) == 2
        _, positions_payload = pubsub.messages[-1]
        assert positions_payload["updated_at"] == positions_updated_at.isoformat()
        assert positions_payload["account_updated_at"] == account_updated_at.isoformat()
        assert positions_payload["positions"][0]["updated_at"] == positions_updated_at.isoformat()

    asyncio.run(_run())


def test_market_data_subscription_retries_after_rejection() -> None:
    async def _run() -> None:
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        helper = _RetryingMarketDataHelper()
        service.configure_market_data_helper(helper, owner_id="account-service")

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
        assert "MES" not in service.get_market_data_subscriptions()

        await asyncio.sleep(1.2)

        subscriptions = service.get_market_data_subscriptions()
        assert helper.ensure_calls >= 2
        assert subscriptions["count"] == 1
        assert subscriptions["items"][0]["symbol"] == "MES"
        assert subscriptions["items"][0]["subscription_id"] == "ticker-mes"

        await service.shutdown()

    asyncio.run(_run())


def test_ticker_update_ignores_non_positive_mark_and_uses_last_price() -> None:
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

        await service._apply_price_update("MES", {"mark": 0, "last": 5003.0})

        cached_account, cached_positions = await service._cache.get()
        assert cached_account is not None
        assert cached_positions[0].mark_price == 5003.0
        assert cached_positions[0].market_price == 5003.0
        assert cached_positions[0].unrealized_pnl == 15.0

    asyncio.run(_run())
