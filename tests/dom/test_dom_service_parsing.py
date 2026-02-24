import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.strategy.dom_service import RedisDomService
from src.dom.service import DomSymbolConfig


class DummyPubSub:
    async def listen(self, channel: str):
        class _Stream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        return _Stream()


async def _gather(coro):
    return await coro


@pytest.mark.asyncio
async def test_to_snapshot_levels_structure():
    service = RedisDomService(DummyPubSub(), channel="market.dom")
    payload = {
        "levels": [
            {"side": "bid", "price": 100.5, "size": 2},
            {"side": "ask", "price": 100.6, "size": 3},
        ],
        "ts_ns": int(datetime.now(timezone.utc).timestamp() * 1_000_000_000),
    }
    snapshot = service._to_snapshot(payload, "ES")
    assert snapshot is not None
    assert len(snapshot.bids) == 1
    assert len(snapshot.asks) == 1


@pytest.mark.asyncio
async def test_to_snapshot_bids_asks_structure():
    service = RedisDomService(DummyPubSub(), channel="market.dom")
    payload = {
        "bids": [{"price": 100.5, "size": 1}],
        "asks": [{"price": 100.6, "size": 2}],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    snapshot = service._to_snapshot(payload, "ES")
    assert snapshot is not None
    assert len(snapshot.bids) == 1
    assert len(snapshot.asks) == 1


@pytest.mark.asyncio
async def test_handle_message_matches_metadata_symbol_and_notifies():
    service = RedisDomService(DummyPubSub(), channel="market.dom")
    await _gather(service.start_symbol(DomSymbolConfig(symbol="ES", depth_levels=5, metadata={})))
    received = {}

    def listener(snapshot):
        received["symbol"] = snapshot.symbol

    service.register_listener(listener)
    payload = {
        "metadata": {"symbol": "ES"},
        "levels": [{"side": "bid", "price": 1, "size": 1}],
    }
    await _gather(service._handle_message(payload))
    assert received.get("symbol") == "ES"


class _DummyBootstrapper:
    def __init__(self) -> None:
        self.ensure_calls: list[dict[str, object]] = []
        self.release_calls: list[dict[str, object]] = []

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
        *,
        source: str,
        streams,
        metadata,
    ):
        self.ensure_calls.append(
            {
                "owner_id": owner_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "source": source,
            }
        )
        return SimpleNamespace(
            success=True,
            subscription_id=symbol,
            symbol_state=None,
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source: str,
    ):
        self.release_calls.append(
            {
                "owner_id": owner_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "source": source,
            }
        )
        return SimpleNamespace(success=True, attempts=1, error=None)


@pytest.mark.asyncio
async def test_stop_symbol_reuses_start_source_hint():
    bootstrapper = _DummyBootstrapper()
    service = RedisDomService(
        DummyPubSub(),
        channel="market.dom",
        bootstrapper=bootstrapper,
        owner_id="strategy-service",
    )
    await service.start_symbol(
        DomSymbolConfig(symbol="ES", depth_levels=5, metadata={"strategy": "DomAlpha"})
    )
    await service.stop_symbol("ES")

    assert bootstrapper.ensure_calls
    assert bootstrapper.release_calls
    assert bootstrapper.ensure_calls[0]["source"] == "DomAlpha"
    assert bootstrapper.release_calls[0]["source"] == "DomAlpha"
