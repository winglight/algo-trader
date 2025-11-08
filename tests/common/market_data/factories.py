"""Test factories for market data subscription payloads."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from src.server.market_data import (
    MarketDataSnapshotEntry,
    MarketDataSnapshotHistoricalEntry,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionSnapshots,
    MarketDataSubscriptionSubscriber,
    MarketDataSymbolState,
)


def _default_symbol_state(symbol: str, *, simplified: str | None = None) -> dict[str, Any]:
    simplified_value = simplified or symbol
    return {
        "symbol": symbol,
        "sec_type": "FUT",
        "exchange": "CME",
        "currency": "USD",
        "local_symbol": f"{symbol}M4",
        "simplified": simplified_value,
    }


def build_subscription_snapshots_payload(
    *,
    subscription_id: str,
    symbol: str,
    price_multiplier: float = 0.5,
    include_historical: bool = True,
    timestamp: datetime | None = None,
    historical_timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Return a dictionary mimicking the downstream snapshot payload."""

    base_timestamp = timestamp or datetime(2024, 6, 1, tzinfo=timezone.utc)
    bar_payload = {
        "subscription_id": subscription_id,
        "symbol": symbol,
        "timestamp": base_timestamp.isoformat(),
        "open": 101.0,
        "high": 101.6,
        "low": 100.8,
        "close": 101.25,
        "volume": 15.0,
    }
    dom_payload = {
        "subscription_id": subscription_id,
        "symbol": symbol,
        "timestamp": base_timestamp.isoformat(),
        "depth": 1,
        "bids": [
            {"price": 101.0, "size": 5.0, "market_maker": "MM1", "position": 0}
        ],
        "asks": [
            {"price": 101.6, "size": 4.0, "market_maker": "MM2", "position": 0}
        ],
    }
    ticker_payload = {
        "subscription_id": subscription_id,
        "symbol": symbol,
        "timestamp": base_timestamp.isoformat(),
        "last": 101.3,
        "bid": 101.0,
        "ask": 101.6,
        "mid_price": 101.3,
        "spread": 0.6,
        "volume": 25.0,
    }

    snapshots: dict[str, Any] = {
        "bars": {"payload": bar_payload, "metadata": {"price_multiplier": price_multiplier}},
        "dom": {"payload": dom_payload, "metadata": {"price_multiplier": price_multiplier}},
        "ticker": {
            "payload": ticker_payload,
            "metadata": {"price_multiplier": price_multiplier},
        },
    }

    if include_historical:
        history_timestamp = historical_timestamp or base_timestamp
        snapshots["historical"] = {
            "bars": [
                {
                    "timestamp": history_timestamp.isoformat(),
                    "open": 200.0,
                    "high": 202.0,
                    "low": 199.0,
                    "close": 201.0,
                    "volume": 10.0,
                }
            ],
            "metadata": {"price_multiplier": price_multiplier},
        }

    return snapshots


def build_subscription_start_payload(
    *,
    subscription_id: str,
    symbol: str,
    status: str = "created",
    stop_allowed: bool = True,
    subscribers: Sequence[Mapping[str, Any]] | None = None,
    snapshots: Mapping[str, Any] | None = None,
    symbol_state: Mapping[str, Any] | None = None,
    snapshot_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a mock response payload for subscription start requests."""

    payload = {
        "subscription_id": subscription_id,
        "status": status,
        "symbol_state": dict(symbol_state or _default_symbol_state(symbol)),
        "stop_allowed": stop_allowed,
        "snapshots": dict(
            snapshots
            or build_subscription_snapshots_payload(
                subscription_id=subscription_id,
                symbol=symbol,
                **(dict(snapshot_kwargs or {})),
            )
        ),
        "subscribers": list(subscribers or []),
    }
    return payload


def build_subscription_config_payload(
    *,
    subscription_id: str,
    symbol: str,
    enable_dom: bool,
    enable_ticker: bool,
    enable_bars: bool,
    stop_allowed: bool = True,
    symbol_state: Mapping[str, Any] | None = None,
    subscribers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a dictionary representing a subscription config entry."""

    payload = {
        "subscription_id": subscription_id,
        "symbol": symbol,
        "sec_type": "FUT",
        "exchange": "CME",
        "currency": "USD",
        "enable_dom": enable_dom,
        "enable_ticker": enable_ticker,
        "enable_bars": enable_bars,
        "stop_allowed": stop_allowed,
        "symbol_state": dict(symbol_state or _default_symbol_state(symbol)),
        "subscribers": list(subscribers or []),
    }
    return payload


def build_subscription_response(
    *,
    subscription_id: str,
    symbol: str,
    status: str = "created",
    stop_allowed: bool = True,
    ticker: Mapping[str, Any] | None = None,
    dom: Mapping[str, Any] | None = None,
    bars: Mapping[str, Any] | None = None,
    historical_bars: Iterable[Mapping[str, Any]] | None = None,
    subscribers: Sequence[Mapping[str, Any]] | None = None,
    symbol_state: Mapping[str, Any] | None = None,
) -> MarketDataSubscriptionResponse:
    """Construct a ``MarketDataSubscriptionResponse`` for strategy/risk tests."""

    snapshots = MarketDataSubscriptionSnapshots()
    if ticker is not None:
        snapshots.ticker = MarketDataSnapshotEntry(payload=dict(ticker))
    if dom is not None:
        snapshots.dom = MarketDataSnapshotEntry(payload=dict(dom))
    if bars is not None:
        snapshots.bars = MarketDataSnapshotEntry(payload=dict(bars))
    if historical_bars is not None:
        snapshots.historical = MarketDataSnapshotHistoricalEntry(
            bars=[dict(item) for item in historical_bars]
        )

    subscriber_entries = [
        MarketDataSubscriptionSubscriber.model_validate(entry)
        if not isinstance(entry, MarketDataSubscriptionSubscriber)
        else entry
        for entry in subscribers or []
    ]

    return MarketDataSubscriptionResponse(
        subscription_id=subscription_id,
        status=status,
        symbol_state=MarketDataSymbolState.model_validate(
            symbol_state or _default_symbol_state(symbol)
        ),
        snapshots=snapshots,
        subscribers=subscriber_entries,
        stop_allowed=stop_allowed,
    )

