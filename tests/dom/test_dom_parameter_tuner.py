from datetime import datetime, timezone
from decimal import Decimal

from src.dom import DomLevel, DomParameterTuner, DomSnapshot


def _make_snapshot(timestamp: datetime, **metrics) -> DomSnapshot:
    metadata = {"metrics": {"timestamp_ns": int(timestamp.timestamp() * 1_000_000_000)}}
    metadata["metrics"].update(metrics)
    return DomSnapshot(
        symbol="ES",
        bids=(DomLevel(price=Decimal("100"), size=Decimal("2")),),
        asks=(DomLevel(price=Decimal("101"), size=Decimal("3")),),
        received_at=timestamp,
        metadata=metadata,
    )


def test_observe_snapshot_adjusts_thresholds_on_false_long() -> None:
    tuner = DomParameterTuner(enabled=True, penalty_step=0.05, penalty_decay=1.0)
    now = datetime(2024, 5, 19, 14, 0, tzinfo=timezone.utc)
    snapshot = _make_snapshot(now, obi5=0.7, ofi=-2.0, cvd=-5.0, trend_score=-0.2)

    thresholds = tuner.observe_snapshot(snapshot)

    assert thresholds["long"]["obi"] > 0.6
    assert thresholds["long"]["ofi"] > 0.0


def test_observe_snapshot_registers_false_sweep() -> None:
    tuner = DomParameterTuner(enabled=True, penalty_step=0.05, penalty_decay=1.0, reversal_window_sec=300)
    now = datetime(2024, 5, 19, 15, 0, tzinfo=timezone.utc)
    sweep_snapshot = _make_snapshot(now, obi5=0.55, ofi=10.0, cvd=3.0, trend_score=0.2)
    sweep_snapshot.metadata["events"] = ["sweep_up"]
    first = tuner.observe_snapshot(sweep_snapshot)

    reversal_snapshot = _make_snapshot(
        now.replace(minute=5), obi5=0.4, ofi=-15.0, cvd=-4.0, trend_score=-0.3
    )
    thresholds = tuner.observe_snapshot(reversal_snapshot)

    assert thresholds["long"]["obi"] > 0.6
    assert thresholds["long"]["obi"] > first["long"]["obi"]


def test_disable_flag_returns_static_thresholds(monkeypatch) -> None:
    monkeypatch.setenv("DOM_DISABLE_PARAMETER_TUNER", "true")
    tuner = DomParameterTuner(enabled=None)
    now = datetime.now(timezone.utc)
    snapshot = _make_snapshot(now, obi5=0.9, ofi=12.0)

    thresholds = tuner.observe_snapshot(snapshot)

    assert thresholds["long"]["obi"] == 0.6
    assert thresholds["short"]["obi"] == 0.4


def test_optimize_with_history_updates_base_thresholds() -> None:
    tuner = DomParameterTuner(enabled=True)
    history = [
        {"obi5": 0.6, "ofi": 8.0, "outcome": 1},
        {"obi5": 0.65, "ofi": 9.0, "outcome": 1},
        {"obi5": 0.62, "ofi": 6.0, "outcome": 0},
    ]

    base = tuner.optimize_with_history(history)

    assert base["long"]["obi"] >= 0.65
    assert base["short"]["obi"] <= 0.35
