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
