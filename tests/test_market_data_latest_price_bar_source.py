from src.market_data.config import _bar_size_from_timeframe
from src.market_data.service import _build_latest_price_payload_from_bar


def test_bar_1s_maps_to_valid_ib_bar_size() -> None:
    assert _bar_size_from_timeframe("bar_1s") == "1 secs"


def test_build_latest_price_payload_from_bar_uses_bar_close() -> None:
    payload = {
        "subscription_id": "MNQ|bar_1s",
        "symbol": "MNQ",
        "sec_type": "FUT",
        "exchange": "CME",
        "local_symbol": "MNQM6",
        "contract_id": 770561201,
        "timeframe": "bar_1s",
        "interval": "1s",
        "bar": {
            "timestamp": "2026-06-10T13:30:00+00:00",
            "end": "2026-06-10T13:30:01+00:00",
            "open": 28850.0,
            "high": 28856.0,
            "low": 28849.0,
            "close": 28855.0,
            "volume": 12.0,
        },
        "metadata": {"source": "market-data"},
    }

    latest = _build_latest_price_payload_from_bar(
        payload,
        subscription_id="MNQ",
    )

    assert latest["subscription_id"] == "MNQ"
    assert latest["price"] == 28855.0
    assert latest["price_source"] == "bar_close_1s"
    assert latest["last"] == 28855.0
    assert latest["close"] == 28855.0
    assert latest["timestamp"] == "2026-06-10T13:30:01+00:00"
    assert latest["start"] == "2026-06-10T13:30:00+00:00"
    assert latest["end"] == "2026-06-10T13:30:01+00:00"
    assert latest["metadata"]["timeframe"] == "bar_1s"
    assert latest["metadata"]["interval"] == "1s"
