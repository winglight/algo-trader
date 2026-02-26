from __future__ import annotations

from src.backtest_service.engine.replay import ReplayEngine


def test_replay_sequence_is_deterministic_for_same_symbol() -> None:
    engine_a = ReplayEngine(default_price=100.0)
    engine_b = ReplayEngine(default_price=100.0)

    seq_a = [engine_a.next_price("MNQ") for _ in range(10)]
    seq_b = [engine_b.next_price("MNQ") for _ in range(10)]

    assert seq_a == seq_b
