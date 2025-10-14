from datetime import datetime, timezone

import pytest

from src.market_data.dom_metrics import DOMAnalyticsProcessor


def _snapshot(ts: datetime, *, bids, asks, mid=None, spread=None):
    return {
        "timestamp": ts.replace(tzinfo=timezone.utc).isoformat(),
        "bids": bids,
        "asks": asks,
        "mid_price": mid,
        "spread": spread,
    }


def test_dom_analytics_processor_computes_features():
    processor = DOMAnalyticsProcessor(depth_levels=3)
    ts1 = datetime(2024, 5, 21, 12, 0, 0)
    snap1 = _snapshot(
        ts1,
        bids=[{"price": 4200.0, "size": 4.0}, {"price": 4199.75, "size": 2.0}],
        asks=[{"price": 4200.5, "size": 3.0}, {"price": 4200.75, "size": 1.0}],
        mid=4200.25,
        spread=0.5,
    )

    metrics1 = processor.update(snap1)
    assert metrics1["timestamp"] == snap1["timestamp"]
    assert 0.0 <= metrics1["obi"] <= 1.0
    assert metrics1["total_bid_size"] == pytest.approx(6.0)
    assert metrics1["total_ask_size"] == pytest.approx(4.0)
    assert metrics1["cvd"] == pytest.approx(metrics1["ofi"])

    ts2 = datetime(2024, 5, 21, 12, 0, 1)
    snap2 = _snapshot(
        ts2,
        bids=[{"price": 4200.25, "size": 5.0}, {"price": 4200.0, "size": 3.0}],
        asks=[{"price": 4200.75, "size": 2.0}, {"price": 4201.0, "size": 2.0}],
        mid=4200.5,
        spread=0.5,
    )

    metrics2 = processor.update(snap2)
    assert metrics2["timestamp"] == snap2["timestamp"]
    assert metrics2["ofi"] != pytest.approx(metrics1["ofi"])
    assert metrics2["cvd"] == pytest.approx(metrics1["cvd"] + metrics2["ofi"])
    assert metrics2["stacking_intensity_buy"] >= 0.0
    assert metrics2["pulling_intensity_sell"] >= 0.0
    assert 0.0 <= metrics2["fake_breakout_prob"] <= 1.0
