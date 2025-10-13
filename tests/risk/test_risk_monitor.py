import asyncio
from collections import defaultdict
from typing import Any

import pytest

from src.risk.models import LossLimit, RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor
from tests.risk.conftest import DummyPublisher


class FakePubSubChannel:
    def __init__(self) -> None:
        self._queues: dict[str, asyncio.Queue[Any]] = defaultdict(asyncio.Queue)

    async def listen(self, channel: str):  # pragma: no cover - exercised in tests
        queue = self._queues[channel]

        async def iterator():
            while True:
                item = await queue.get()
                yield item

        return iterator()

    async def publish(self, channel: str, message: Any) -> None:
        await self._queues[channel].put(message)


@pytest.mark.anyio
async def test_monitor_triggers_loss_events(
    dummy_publisher: DummyPublisher, risk_repository
) -> None:
    settings = RiskServiceSettings(
        alerts_channel="risk.alert",
        market_data_channel_prefix="",
        market_data_ticker_channel="market.ticker",
        account_channel_prefix="",
        account_positions_channel="account.positions",
    )
    service = RiskService(settings=settings, publisher=dummy_publisher, repository=risk_repository)
    state_store = RiskStateStore()
    service.set_state_store(state_store)
    await service.startup()

    await service.upsert_rule(
        RiskRule(
            rule_id="loss", symbol="ES", loss_limit=LossLimit(max_unrealized=10.0)
        )
    )

    pubsub = FakePubSubChannel()
    monitor = RiskDataMonitor(settings, service, pubsub, state_store)
    await monitor.start()

    await pubsub.publish(
        "market.ticker",
        {"symbol": "ES", "mid_price": 110.0, "timestamp": "2024-05-31T12:00:00+00:00"},
    )
    await pubsub.publish(
        "account.positions",
        {
            "updated_at": "2024-05-31T12:00:00+00:00",
            "positions": [{"symbol": "ES", "position": 1, "avg_cost": 110.0}],
        },
    )
    await asyncio.sleep(0.05)

    assert not dummy_publisher.messages

    await pubsub.publish(
        "market.ticker",
        {"symbol": "ES", "mid_price": 95.0, "timestamp": "2024-05-31T12:00:05+00:00"},
    )
    await asyncio.sleep(0.1)

    assert any(channel == settings.alerts_channel for channel, _ in dummy_publisher.messages)

    await monitor.stop()
    await service.shutdown()
