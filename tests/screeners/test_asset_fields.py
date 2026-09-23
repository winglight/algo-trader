from datetime import datetime, timedelta, timezone

from src.screeners.asset_fields import (
    merge_missing_reference_fields,
    reusable_preview_fields,
)


def test_stale_snapshot_reuses_only_reference_fields() -> None:
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
    fields, ready = reusable_preview_fields(
        {
            "fresh": True,
            "status": "READY",
            "fetchedAt": (now - timedelta(minutes=5)).isoformat(),
            "fields": {
                "price": 10.0,
                "bid": 9.9,
                "volume": 1000,
                "has_news": True,
                "sector": "Technology",
                "float_shares": 500_000,
            },
        },
        now=now,
    )

    assert ready is False
    assert fields == {"sector": "Technology", "float_shares": 500_000}


def test_historical_candidate_only_accepts_missing_reference_fields() -> None:
    merged = merge_missing_reference_fields(
        {"price": 10.0, "sector": "Existing"},
        {"price": 20.0, "sector": "Current", "industry": "Software"},
    )

    assert merged == {
        "price": 10.0,
        "sector": "Existing",
        "industry": "Software",
    }


def test_recent_reference_only_cache_is_not_a_reusable_snapshot() -> None:
    now = datetime(2026, 9, 23, 10, 0, tzinfo=timezone.utc)
    fields, ready = reusable_preview_fields(
        {
            "fresh": True,
            "status": "READY",
            "fetchedAt": now.isoformat(),
            "fields": {
                "sector": "Technology",
                "industry": "Software",
                "float_shares": 500_000,
                "has_news": True,
            },
        },
        now=now,
    )

    assert ready is False
    assert fields == {
        "sector": "Technology",
        "industry": "Software",
        "float_shares": 500_000,
    }
