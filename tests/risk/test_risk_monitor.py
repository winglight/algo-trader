import asyncio
from collections import defaultdict
from typing import Any

import pytest

from src.market_data.pricing import PriceNormalizer
from src.risk.models import LossLimit, RiskRule
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor
from tests.risk.conftest import DummyPublisher


class FakePubSubChannel:
    def __init__(self) -> None:
        self._channels: dict[str, list[asyncio.Queue[Any]]] = defaultdict(list)
        self._patterns: dict[str, list[asyncio.Queue[Any]]] = defaultdict(list)

    async def listen(self, channel: str):  # pragma: no cover - exercised in tests
        queue: asyncio.Queue[Any] = asyncio.Queue()
        if any(token in channel for token in ("*", "?")):
            self._patterns[channel].append(queue)
            containers = self._patterns[channel]
        else:
            self._channels[channel].append(queue)
            containers = self._channels[channel]

        async def iterator():
            try:
                while True:
                    item = await queue.get()
                    yield item
            finally:
                try:
                    containers.remove(queue)
                except ValueError:  # pragma: no cover - defensive cleanup
                    pass

        return iterator()

    async def publish(self, channel: str, message: Any) -> None:
        for queue in list(self._channels.get(channel, [])):
            await queue.put(message)
        for pattern, queues in list(self._patterns.items()):
            if not queues:
                continue
            if not _matches_pattern(channel, pattern):
                continue
            for queue in list(queues):
                await queue.put(message)


def _matches_pattern(channel: str, pattern: str) -> bool:
    if "*" not in pattern and "?" not in pattern:
        return channel == pattern
    from fnmatch import fnmatch

    return fnmatch(channel, pattern)


def _ticker_symbol_channel(settings, symbol: str) -> str:
    return (
        f"{settings.market_data_channel_prefix}{settings.market_data_ticker_channel}-{symbol}"
    )


@pytest.mark.anyio
async def test_monitor_uses_prefixed_account_channel(
    dummy_publisher: DummyPublisher, risk_repository, risk_settings_factory
) -> None:
    settings = risk_settings_factory(
        alerts_channel="risk.alert",
        market_data_channel_prefix="",
        market_data_ticker_channel="market.ticker",
        account_channel_prefix="qa.",
        account_positions_channel="qa.account.positions",
    )
    service = RiskService(settings=settings, publisher=dummy_publisher, repository=risk_repository)
    state_store = RiskStateStore()
    service.set_state_store(state_store)
    await service.startup()

    pubsub = FakePubSubChannel()
    monitor = RiskDataMonitor(settings, service, pubsub, state_store)
    await monitor.start()
    await asyncio.sleep(0)

    assert "qa.account.positions" in pubsub._channels

    await monitor.stop()
    await service.shutdown()


@pytest.mark.anyio
async def test_monitor_triggers_loss_events(
    dummy_publisher: DummyPublisher, risk_repository, risk_settings_factory
) -> None:
    settings = risk_settings_factory(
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
            id="loss", symbol="ES", loss_limit=LossLimit(max_unrealized=10.0)
        )
    )

    pubsub = FakePubSubChannel()
    monitor = RiskDataMonitor(settings, service, pubsub, state_store)
    await monitor.start()
    await asyncio.sleep(0)

    market_ticker_symbol_channel = _ticker_symbol_channel(settings, "ES")
    account_positions_channel = (
        f"{settings.account_channel_prefix}{settings.account_positions_channel}"
    )

    await pubsub.publish(
        market_ticker_symbol_channel,
        {
            "symbol": "ES",
            "mid_price": 110.0,
            "timestamp": "2024-05-31T12:00:00+00:00",
        },
    )
    await pubsub.publish(
        account_positions_channel,
        {
            "updated_at": "2024-05-31T12:00:00+00:00",
            "positions": [
                {
                    "symbol": "ES",
                    "position": 1,
                    "avg_cost": 110.0,
                    "price_scale": 1.0,
                    "price_scale_source": "default",
                }
            ],
        },
    )
    await asyncio.sleep(0.05)

    assert not dummy_publisher.messages

    await pubsub.publish(
        market_ticker_symbol_channel,
        {
            "symbol": "ES",
            "mid_price": 95.0,
            "timestamp": "2024-05-31T12:00:05+00:00",
        },
    )
    await asyncio.sleep(0.1)

    assert any(channel == settings.alerts_channel for channel, _ in dummy_publisher.messages)

    await monitor.stop()
    await service.shutdown()


@pytest.mark.anyio
async def test_monitor_normalizes_missing_scale(
    dummy_publisher: DummyPublisher, risk_repository, risk_settings_factory
) -> None:
    settings = risk_settings_factory(
        alerts_channel="risk.alert",
        market_data_channel_prefix="",
        market_data_ticker_channel="market.ticker",
        account_channel_prefix="",
        account_positions_channel="account.positions",
        price_normalization_rules={"FUT:MNQ": 0.5},
    )
    service = RiskService(settings=settings, publisher=dummy_publisher, repository=risk_repository)
    normalizer = PriceNormalizer(rules=settings.price_normalization_rules)
    state_store = RiskStateStore(normalizer=normalizer)
    service.set_state_store(state_store)
    await service.startup()

    await service.upsert_rule(
        RiskRule(
            id="mnq-loss", symbol="MNQ", loss_limit=LossLimit(max_unrealized=10.0)
        )
    )

    pubsub = FakePubSubChannel()
    monitor = RiskDataMonitor(settings, service, pubsub, state_store)
    await monitor.start()
    await asyncio.sleep(0)

    market_ticker_symbol_channel = _ticker_symbol_channel(settings, "MNQ")
    account_positions_channel = (
        f"{settings.account_channel_prefix}{settings.account_positions_channel}"
    )

    await pubsub.publish(
        market_ticker_symbol_channel,
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "mid_price": 200.0,
            "timestamp": "2024-05-31T12:00:00+00:00",
        },
    )
    await pubsub.publish(
        account_positions_channel,
        {
            "updated_at": "2024-05-31T12:00:00+00:00",
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": 1,
                    "avg_cost": 200.0,
                    "price_scale": 0.5,
                    "price_scale_source": "account.snapshot",
                }
            ],
        },
    )
    await asyncio.sleep(0.05)

    await pubsub.publish(
        market_ticker_symbol_channel,
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "mid_price": 150.0,
            "timestamp": "2024-05-31T12:00:05+00:00",
        },
    )
    await asyncio.sleep(0.1)

    assert any(channel == settings.alerts_channel for channel, _ in dummy_publisher.messages)

    position_state = await state_store.get_position("MNQ")
    assert position_state is not None
    assert position_state.avg_cost == pytest.approx(200.0)
    assert position_state.price_scale == pytest.approx(0.5)

    price_state = await state_store.get_price("MNQ")
    assert price_state is not None
    assert price_state.mid_price == pytest.approx(150.0)
    assert price_state.price_scale is None

    await monitor.stop()
    await service.shutdown()


@pytest.mark.anyio
async def test_monitor_disables_rules_for_flat_positions(
    dummy_publisher: DummyPublisher, risk_repository, risk_settings_factory
) -> None:
    settings = risk_settings_factory(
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

    persisted_rule = await service.upsert_rule(
        RiskRule(
            id="loss",
            symbol="ES",
            loss_limit=LossLimit(max_unrealized=10.0),
        )
    )

    pubsub = FakePubSubChannel()
    monitor = RiskDataMonitor(settings, service, pubsub, state_store)
    await monitor.start()
    await asyncio.sleep(0)

    account_positions_channel = (
        f"{settings.account_channel_prefix}{settings.account_positions_channel}"
    )

    rule_before = await service.get_rule(persisted_rule.id)
    assert rule_before is not None and rule_before.enabled

    await pubsub.publish(
        account_positions_channel,
        {
            "updated_at": "2024-06-01T00:00:00+00:00",
            "positions": [
                {
                    "symbol": "ES",
                    "position": 0,
                    "avg_cost": 100.0,
                }
            ],
        },
    )

    await asyncio.sleep(0.05)

    rule_after = await service.get_rule(persisted_rule.id)
    assert rule_after is not None
    assert not rule_after.enabled

    stored_rule = await risk_repository.get_rule(persisted_rule.id)
    assert stored_rule is not None
    assert not stored_rule.enabled

    await monitor.stop()
    await service.shutdown()
