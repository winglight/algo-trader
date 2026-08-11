from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scripts.validation.phase4_public_stream_gate import (
    StreamStats,
    _enforce_continuous_liveness,
    _record_message,
)
from scripts.validation.phase4_read_only_gate import GateFailure


def test_trade_silence_is_not_treated_as_transport_failure() -> None:
    stat = StreamStats(
        label="ETH/USDT:trade",
        channel="broker_runner.stream." + "a" * 32,
        last_received_monotonic=10.0,
    )

    _enforce_continuous_liveness(
        stat,
        received_monotonic=131.0,
        started_monotonic=0.0,
    )


def test_ticker_silence_remains_fail_closed() -> None:
    stat = StreamStats(
        label="ETH/USDT:ticker",
        channel="broker_runner.stream." + "b" * 32,
        last_received_monotonic=10.0,
    )

    with pytest.raises(GateFailure, match="maximum continuous gap"):
        _enforce_continuous_liveness(
            stat,
            received_monotonic=131.0,
            started_monotonic=0.0,
        )


def test_stale_trade_payload_remains_fail_closed() -> None:
    received_at = datetime(2026, 8, 11, 0, 0, tzinfo=UTC)
    stat = StreamStats(
        label="ETH/USDT:trade",
        channel="broker_runner.stream." + "c" * 32,
    )
    envelope = {
        "stream_type": "tick_by_tick",
        "adapter_id": "ccxt_crypto",
        "executionTargetId": "okx-spot-demo-paper-1",
        "marketDataTargetId": "okx-spot-demo-market-1",
        "sequence": 1,
        "payload": {
            "time": (received_at - timedelta(seconds=121)).isoformat(),
        },
    }

    with pytest.raises(GateFailure, match="stale trade payload"):
        _record_message(
            stat,
            envelope,
            received_monotonic=1.0,
            received_at=received_at,
        )


def _bar_envelope(received_at: datetime, *, age_seconds: int) -> dict[str, object]:
    return {
        "stream_type": "historical_bars",
        "adapter_id": "ccxt_crypto",
        "executionTargetId": "okx-spot-demo-paper-1",
        "marketDataTargetId": "okx-spot-demo-market-1",
        "sequence": 1,
        "payload": {
            "time": (received_at - timedelta(seconds=age_seconds)).isoformat(),
        },
    }


def test_live_five_minute_bar_accepts_candle_start_timestamp() -> None:
    received_at = datetime(2026, 8, 11, 0, 4, 59, tzinfo=UTC)
    stat = StreamStats(
        label="BTC/USDT:bar",
        channel="broker_runner.stream." + "d" * 32,
    )

    _record_message(
        stat,
        _bar_envelope(received_at, age_seconds=299),
        received_monotonic=1.0,
        received_at=received_at,
    )

    assert stat.count == 1
    assert stat.max_payload_age_seconds == 299


def test_bar_payload_older_than_timeframe_budget_fails_closed() -> None:
    received_at = datetime(2026, 8, 11, 0, 6, 1, tzinfo=UTC)
    stat = StreamStats(
        label="BTC/USDT:bar",
        channel="broker_runner.stream." + "e" * 32,
    )

    with pytest.raises(GateFailure, match="stale bar payload"):
        _record_message(
            stat,
            _bar_envelope(received_at, age_seconds=361),
            received_monotonic=1.0,
            received_at=received_at,
        )
