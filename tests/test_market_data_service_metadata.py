from __future__ import annotations

import asyncio

from ati_shared_sdk.common.discovery import ServiceEndpointResolver, ServiceInstance
from src.market_data.application import _build_registration_metadata
from src.market_data.config import (
    MarketDataApiSettings,
    MarketDataServiceSettings,
    MarketDataSubscription,
)
from ati_shared_sdk.shared.service_config import ServiceConfigResolver


def test_market_data_registration_exposes_symbol_channel_patterns() -> None:
    metadata = _build_registration_metadata(
        MarketDataApiSettings(),
        MarketDataServiceSettings(),
    )

    redis_config = metadata["config"]["redis"]

    assert redis_config["channels"]["latest_price"] == "market.price.latest"
    assert redis_config["channel_patterns"]["latest_price"] == "market.price.latest-*"
    assert redis_config["channel_patterns"]["ticker"] == "market.ticker-*"
    assert redis_config["channel_patterns"]["bar"] == "market.bar-*"


def test_service_config_resolver_preserves_redis_channel_patterns() -> None:
    asyncio.run(_assert_service_config_resolver_preserves_redis_channel_patterns())


def test_service_endpoint_resolver_keeps_last_known_url_when_discovery_misses() -> None:
    asyncio.run(_assert_service_endpoint_resolver_keeps_last_known_url_when_discovery_misses())


def test_subscription_resolves_bar_timeframe_from_nested_bar_subscriber_metadata() -> None:
    subscription = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={
            "bars": {
                "subscribers": [
                    {
                        "owner_id": "risk-service",
                        "source": "risk-service",
                        "timeframe": "bar_5m",
                    }
                ]
            }
        },
    )

    assert subscription.resolved_bar_timeframe(MarketDataServiceSettings()) == "bar_5m"
    assert subscription.bar_timeframe == "bar_5m"


def test_subscription_normalizes_compact_strategy_history_duration_for_brokers() -> None:
    settings = MarketDataServiceSettings()

    daily = MarketDataSubscription(
        symbol="NVDA",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="5m",
        bar_duration="10d",
    )
    intraday = MarketDataSubscription(
        symbol="NVDA",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="1m",
        bar_duration="30m",
    )

    assert daily.resolved_bar_duration(settings) == "10 D"
    assert intraday.resolved_bar_duration(settings) == "1800 S"


async def _assert_service_config_resolver_preserves_redis_channel_patterns() -> None:
    instance = ServiceInstance(
        name="market-data",
        url="http://market-data-service:8102",
        metadata={
            "config": {
                "redis": {
                    "channel_prefix": "",
                    "channels": {"latest_price": "market.price.latest"},
                    "channel_patterns": {"latest_price": "market.price.latest-*"},
                },
            },
        },
    )
    resolver = ServiceConfigResolver(
        "market-data",
        resolver=lambda _name: _resolved(instance),
    )

    config = await resolver.resolve(force=True)

    assert config.redis.channels["latest_price"] == "market.price.latest"
    assert config.redis.channel_patterns["latest_price"] == "market.price.latest-*"


async def _assert_service_endpoint_resolver_keeps_last_known_url_when_discovery_misses() -> None:
    calls = 0

    async def _resolver(_name: str) -> ServiceInstance | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ServiceInstance(
                name="market-data",
                url="http://market-data-service:8102",
                status="online",
            )
        return None

    resolver = ServiceEndpointResolver(
        None,
        "market-data",
        refresh_interval=0,
        resolver=_resolver,
    )

    assert await resolver.refresh(force=True) == "http://market-data-service:8102"
    assert await resolver.refresh(force=True) == "http://market-data-service:8102"


async def _resolved(instance: ServiceInstance) -> ServiceInstance:
    return instance
