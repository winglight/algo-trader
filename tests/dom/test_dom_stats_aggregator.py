from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.dom import (
    DomCacheManager,
    DomDepthUpdate,
    DomLevel,
    DomSnapshot,
    DomStatsAggregator,
)


def _make_snapshot(symbol: str, received_at: datetime) -> DomSnapshot:
    bids = (DomLevel(price=Decimal("100"), size=Decimal("2")),)
    asks = (DomLevel(price=Decimal("101"), size=Decimal("3")),)
    return DomSnapshot(symbol=symbol, bids=bids, asks=asks, received_at=received_at, metadata={})


def _apply_update(manager: DomCacheManager, snapshot: DomSnapshot) -> DomSnapshot:
    update = DomDepthUpdate(
        symbol=snapshot.symbol,
        bids=snapshot.bids,
        asks=snapshot.asks,
        received_at=snapshot.received_at,
        metadata={},
    )
    return manager.apply_update(update)


def test_process_snapshot_produces_stats(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path / "cache", flush_interval=0.0)
    aggregator = DomStatsAggregator(manager, base_dir=tmp_path / "stats", flush_interval=0.0, max_points=10)

    now = datetime.now(timezone.utc)
    snapshot = _make_snapshot("ES", now)
    cached = _apply_update(manager, snapshot)
    aggregator.process_snapshot(cached)

    stats = aggregator.get_stats("ES")
    assert stats["symbol"] == "ES"
    assert stats["meta"]["count"] == 1
    point = stats["points"][0]
    assert point["mid_price"] == 100.5
    assert point["spread"] == 1.0
    assert stats["summary"]["mid_price"]["avg"] == 100.5

    aggregator.shutdown()


def test_get_stats_respects_lookback_and_max_points(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path / "cache", flush_interval=0.0)
    aggregator = DomStatsAggregator(manager, base_dir=tmp_path / "stats", flush_interval=0.0, max_points=10)

    now = datetime.now(timezone.utc)
    old_snapshot = _make_snapshot("CL", now - timedelta(seconds=120))
    recent_snapshot = _make_snapshot("CL", now)

    aggregator.process_snapshot(_apply_update(manager, old_snapshot))
    aggregator.process_snapshot(_apply_update(manager, recent_snapshot))

    stats = aggregator.get_stats("CL", lookback_seconds=30, max_points=1)
    assert stats["meta"]["count"] == 1
    assert len(stats["points"]) == 1
    assert stats["points"][0]["timestamp_ms"] >= recent_snapshot.received_at.timestamp() * 1000.0

    aggregator.shutdown()


def test_flush_persists_payload(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path / "cache", flush_interval=0.0)
    aggregator = DomStatsAggregator(manager, base_dir=tmp_path / "stats", flush_interval=0.0, max_points=5)

    now = datetime.now(timezone.utc)
    aggregator.process_snapshot(_apply_update(manager, _make_snapshot("NQ", now)))

    aggregator.flush()

    files = list((tmp_path / "stats").glob("dom_stats_*.json"))
    assert files, "expected persisted stats file"
    payload = files[0].read_text(encoding="utf-8")
    assert "NQ" in payload

    aggregator.shutdown()
