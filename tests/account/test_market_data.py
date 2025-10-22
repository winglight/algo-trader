import asyncio
from collections import defaultdict
from typing import Any, Mapping

import pytest

from src.account.service import AccountDataService
from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.ib.client import AccountSummaryItem, PositionItem

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakePubSubChannel:
    def __init__(self) -> None:
        self.messages: list[tuple[str, Mapping[str, Any]]] = []
        self._channels: defaultdict[str, list[asyncio.Queue[Mapping[str, Any]]]] = defaultdict(list)
        self._patterns: defaultdict[str, list[asyncio.Queue[Mapping[str, Any]]]] = defaultdict(list)

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        self.messages.append((channel, message))
        for queue in list(self._channels.get(channel, [])):
            await queue.put(message)
        for pattern, queues in list(self._patterns.items()):
            if not queues:
                continue
            if _matches_pattern(channel, pattern):
                for queue in list(queues):
                    await queue.put(message)
        return 1

    async def listen(self, channel: str):
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue()
        containers: list[asyncio.Queue[Mapping[str, Any]]]
        if _is_pattern(channel):
            containers = self._patterns[channel]
        else:
            containers = self._channels[channel]
        containers.append(queue)

        async def iterator():
            try:
                while True:
                    payload = await queue.get()
                    yield payload
            finally:
                try:
                    containers.remove(queue)
                except ValueError:  # pragma: no cover - defensive cleanup
                    pass

        return iterator()


def _is_pattern(channel: str) -> bool:
    return any(token in channel for token in ("*", "?"))


def _matches_pattern(channel: str, pattern: str) -> bool:
    if not _is_pattern(pattern):
        return channel == pattern
    from fnmatch import fnmatch

    return fnmatch(channel, pattern)


class RecordingBootstrapper:
    def __init__(self) -> None:
        self.ensured: list[tuple[str, str]] = []
        self.released: list[tuple[str, str]] = []

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles: Mapping[str, float | None],
        metadata: Mapping[str, str] | None = None,
    ) -> SubscriptionEnsureResult:
        self.ensured.append((owner_id, symbol))
        return SubscriptionEnsureResult(success=True, subscription_id=f"{symbol}-sub", attempts=1)

    async def release_subscription(
        self, owner_id: str, symbol: str, timeframe: str | None
    ) -> SubscriptionReleaseResult:
        self.released.append((owner_id, symbol))
        return SubscriptionReleaseResult(success=True, subscription_id=f"{symbol}-sub", attempts=1)


class StubIBClient:
    def __init__(self, summary: list[AccountSummaryItem], positions: list[PositionItem]) -> None:
        self.summary = summary
        self.positions = positions

    async def get_account_summary(self) -> list[AccountSummaryItem]:
        return list(self.summary)

    async def get_positions(self) -> list[PositionItem]:
        return list(self.positions)

    async def get_account_pnl(self, account: str | None = None) -> Mapping[str, float | None] | None:
        return None

    async def disconnect(self) -> None:  # pragma: no cover - simple stub
        return None


async def _collect_positions_message(pubsub: FakePubSubChannel, channel: str) -> Mapping[str, Any]:
    for published_channel, payload in reversed(pubsub.messages):
        if published_channel == channel:
            return payload
    raise AssertionError(f"No payload published for {channel}")


@pytest.mark.anyio("asyncio")
async def test_market_data_prices_enrich_positions(account_settings_factory) -> None:
    settings = account_settings_factory(
        {
            "ACCOUNT_PUBLISH_ON_STARTUP": False,
            "ACCOUNT_REDIS_CHANNEL_PREFIX": "",
        }
    )
    pubsub = FakePubSubChannel()
    bootstrapper = RecordingBootstrapper()

    summary_items = [
        AccountSummaryItem(account="DU123", tag="NetLiquidation", value="100000", currency="USD"),
    ]
    position_items = [
        PositionItem(
            account="DU123",
            contract_id=1,
            symbol="ES",
            sec_type="FUT",
            exchange="GLOBEX",
            currency="USD",
            position=2.0,
            avg_cost=100.0,
        )
    ]
    ib_client = StubIBClient(summary_items, position_items)

    service = AccountDataService(
        settings,
        ib_client_factory=lambda: ib_client,
        redis_manager=None,
        command_queue=None,
        pubsub=pubsub,
    )

    service.configure_market_data(
        bootstrapper=bootstrapper,
        pubsub=pubsub,
        channel_prefix="",
        ticker_channel="market.ticker",
        subscription_owner="account-service",
        throttles={"ticker": settings.market_data_ticker_throttle_seconds},
    )

    await service.startup()
    await service.refresh()

    assert ("account-service", "ES") in bootstrapper.ensured
    manager = service._market_data_manager
    assert manager is not None
    assert manager._listener_task is not None
    assert manager._pubsub is pubsub
    assert manager._ticker_pattern == "market.ticker-*"
    normalised_scale = settings.price_normalization_rules.get("ES", 1.0)
    for _ in range(5):
        if "market.ticker-*" in pubsub._patterns:
            break
        await asyncio.sleep(0.02)
    assert "market.ticker-*" in pubsub._patterns

    await pubsub.publish(
        "market.ticker-ES",
        {
            "symbol": "ES",
            "mid_price": 110.0,
            "timestamp": "2024-05-31T12:00:00+00:00",
        },
    )
    await asyncio.sleep(0.2)
    assert manager._prices.get("ES") == pytest.approx(110.0 * normalised_scale)

    await service.publish_once()

    positions_payload = await _collect_positions_message(
        pubsub, settings.redis_positions_channel
    )
    position_entry = positions_payload["positions"][0]
    assert position_entry["market_price"] == pytest.approx(110.0 * settings.price_normalization_rules.get("ES", 1.0))
    assert position_entry["position"] == pytest.approx(2.0)
    assert position_entry["avg_cost"] == pytest.approx(100.0 * normalised_scale)
    expected_unrealized = (position_entry["market_price"] - position_entry["avg_cost"]) * position_entry["position"]
    price_scale = position_entry.get("price_scale")
    if price_scale:
        expected_unrealized = expected_unrealized / price_scale
    assert position_entry["unrealized_pnl"] == pytest.approx(expected_unrealized)

    ib_client.positions = []
    await service.refresh()
    assert ("account-service", "ES") in bootstrapper.released

    await service.shutdown()
