from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scripts.validation.phase8_broker_e2e import Phase8Error
from scripts.validation.phase8_soak import SoakStats, _parse_args


def test_soak_stats_records_trade_quote_and_stream_counts() -> None:
    stats = SoakStats()
    now = datetime.now(timezone.utc)
    alerts = stats.observe_event(
        subscribed_symbol="AAPL",
        event="market.ticker",
        payload={
            "symbol": "AAPL",
            "timestamp": now.isoformat(),
            "last_price": 200.0,
            "bid": 199.9,
            "ask": 200.1,
        },
        received_at=now,
    )

    assert alerts == []
    assert stats.counts["AAPL|market.ticker"] == 1
    assert stats.trade_samples["AAPL"] == 1
    assert stats.quote_samples["AAPL"] == 1


def test_soak_stats_fails_closed_on_lag_over_sixty_seconds() -> None:
    stats = SoakStats()
    now = datetime.now(timezone.utc)
    alerts = stats.observe_event(
        subscribed_symbol="SPY",
        event="market.price.latest",
        payload={"symbol": "SPY", "timestamp": (now - timedelta(seconds=61)).isoformat()},
        received_at=now,
    )

    assert any(item["severity"] == "fatal" for item in alerts)
    assert stats.fatal_reasons == ["market_data_lag_stop:SPY|market.price.latest"]


def test_soak_stats_fails_closed_on_timestamp_regression() -> None:
    stats = SoakStats()
    now = datetime.now(timezone.utc)
    stats.observe_event(
        subscribed_symbol="AAPL",
        event="market.bar",
        payload={"symbol": "AAPL", "end_time": now.isoformat()},
        received_at=now,
    )
    alerts = stats.observe_event(
        subscribed_symbol="AAPL",
        event="market.bar",
        payload={"symbol": "AAPL", "end_time": (now - timedelta(seconds=1)).isoformat()},
        received_at=now,
    )

    assert any(item["reason"] == "timestamp_regression:AAPL|market.bar" for item in alerts)
    assert stats.timestamp_regressions == 1


def test_soak_stats_records_duplicate_payload_without_secret_material() -> None:
    stats = SoakStats()
    now = datetime.now(timezone.utc)
    payload = {"symbol": "SPY", "timestamp": now.isoformat(), "price": 600.0}
    stats.observe_event(
        subscribed_symbol="SPY",
        event="market.price.latest",
        payload=payload,
        received_at=now,
    )
    alerts = stats.observe_event(
        subscribed_symbol="SPY",
        event="market.price.latest",
        payload=payload,
        received_at=now,
    )

    assert stats.duplicate_events == 1
    notice = next(item for item in alerts if item["reason"].startswith("duplicate_event:"))
    assert len(notice["payload_fingerprint"]) == 16


def test_soak_args_reject_remote_or_unapproved_inputs(tmp_path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("value\n", encoding="utf-8")
    secret.chmod(0o600)
    with pytest.raises(Phase8Error, match="loopback"):
        _parse_args(
            [
                "--base-url",
                "https://public.example.com",
                "--admin-password-file",
                str(secret),
                "--run-id",
                "run",
                "--duration-seconds",
                "1",
            ]
        )
    with pytest.raises(Phase8Error, match="AAPL"):
        _parse_args(
            [
                "--admin-password-file",
                str(secret),
                "--run-id",
                "run",
                "--duration-seconds",
                "1",
                "--symbols",
                "TSLA",
            ]
        )
