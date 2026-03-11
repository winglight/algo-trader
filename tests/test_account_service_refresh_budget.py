from __future__ import annotations

import asyncio
from datetime import timezone

from src.account.config import AccountServiceSettings
from src.account.service import AccountDataService, AccountSnapshot, PositionSnapshot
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

        service._publish = _capture_publish  # type: ignore[method-assign]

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
        assert published_account.metrics["UnrealizedPnL"] == 25.0
        assert published_account.updated_at >= before
        assert published_account.updated_at.tzinfo == timezone.utc

    asyncio.run(_run())
