import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.dom import (
    DomCacheManager,
    DomDepthUpdate,
    DomLevel,
    DomSnapshot,
)


def _make_update(symbol: str, *, received_at: datetime | None = None) -> DomDepthUpdate:
    if received_at is None:
        received_at = datetime.now(timezone.utc)
    bids = (
        DomLevel(price=Decimal("100"), size=Decimal("2")),
        DomLevel(price=Decimal("99"), size=Decimal("3")),
    )
    asks = (
        DomLevel(price=Decimal("101"), size=Decimal("2")),
        DomLevel(price=Decimal("102"), size=Decimal("4")),
    )
    return DomDepthUpdate(symbol=symbol, bids=bids, asks=asks, received_at=received_at, metadata={})


def test_apply_update_returns_snapshot_and_metrics(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path)

    update = _make_update("ES")
    snapshot = manager.apply_update(update)

    assert isinstance(snapshot, DomSnapshot)
    history = manager.get_history("ES")
    assert history.snapshots[-1] == snapshot
    metrics = manager.get_latest_metrics("ES")
    assert metrics["mid_price"] == 100.5
    assert metrics["spread"] == 1.0
    assert metrics["total_bid_size"] == 5.0
    assert metrics["total_ask_size"] == 6.0


def test_retention_prunes_old_snapshots(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path, retention=timedelta(seconds=1))

    old_time = datetime.now(timezone.utc) - timedelta(seconds=5)
    manager.apply_update(_make_update("CL", received_at=old_time))
    manager.apply_update(_make_update("CL"))

    history = manager.get_history("CL")
    assert len(history.snapshots) == 1
    assert history.snapshots[0].received_at > old_time


def test_flush_persists_json_payload(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path, flush_interval=0.0)

    manager.apply_update(_make_update("NQ"))
    asyncio.run(manager.flush())

    cache_files = list(tmp_path.glob("dom_cache_*.json"))
    assert cache_files, "expected cache file to be created"
    payload = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert "snapshots" in payload and payload["snapshots"], "snapshots missing"
    assert "metrics" in payload and payload["metrics"], "metrics missing"
    level = payload["snapshots"][0]["bids"][0]
    assert level["price"] == "100"


def test_update_metric_writes_changes(tmp_path) -> None:
    manager = DomCacheManager(base_dir=tmp_path, flush_interval=0.0)

    manager.apply_update(_make_update("GC"))
    metrics = manager.get_latest_metrics("GC")
    timestamp_ms = metrics["timestamp_ms"]

    updated = manager.update_metric("GC", timestamp_ms=timestamp_ms, updates={"signal_id": "abc", "score": 5})
    assert updated is True

    updated_again = manager.update_metric("GC", signal_id="abc", updates={"score": 10})
    assert updated_again is True

    history = manager.get_history("GC")
    assert history.metrics[-1]["score"] == 10
