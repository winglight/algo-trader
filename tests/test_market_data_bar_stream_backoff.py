from src.market_data.service import (
    _competing_session_backoff_seconds,
    _is_competing_live_session_error,
)


def test_competing_session_error_detection() -> None:
    assert _is_competing_live_session_error(
        "Error 10197, reqId 58: No market data during competing live session"
    )
    assert _is_competing_live_session_error("No market data during competing live session")
    assert _is_competing_live_session_error(
        "Error 162: Historical Market Data Service error message:Trading TWS session is connected from a different IP address"
    )
    assert _is_competing_live_session_error("Error 10182: Failed to request live updates") is False


def test_competing_session_backoff_grows_and_caps() -> None:
    assert _competing_session_backoff_seconds(failures=1, default_delay=3.0) == 5.0
    assert _competing_session_backoff_seconds(failures=2, default_delay=3.0) == 10.0
    assert _competing_session_backoff_seconds(failures=5, default_delay=3.0) == 80.0
    assert _competing_session_backoff_seconds(failures=10, default_delay=3.0) == 120.0
