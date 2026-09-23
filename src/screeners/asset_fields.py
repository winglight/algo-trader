"""Shared Screener asset-field normalization and cache semantics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.dto import HistoricalBar

from .enrichment_fields import float_shares_from_snapshot


_US_MARKET_TIMEZONE = ZoneInfo("America/New_York")

# These values describe the issuer/contract and can safely fill a missing field
# in a historical Candidate row. Everything else is treated as point-in-time
# data so a current quote can never overwrite an older candidate snapshot.
REFERENCE_FIELD_KEYS = frozenset(
    {
        "sector",
        "industry",
        "subIndustry",
        "classificationScheme",
        "classificationStatus",
        "float_shares",
    }
)

POINT_IN_TIME_FIELD_KEYS = frozenset(
    {"price", "bid", "ask", "volume", "sessionCumVolume", "change_pct", "high_of_day"}
)


def normalize_asset_fields(
    snapshot: Mapping[str, Any],
    bars: Sequence[HistoricalBar],
    *,
    has_news: bool | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Normalize quote/history fields identically for Preview and Runtime."""

    def numeric(*keys: str) -> float | None:
        for key in keys:
            value = snapshot.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None

    sessions = _historical_sessions(bars)
    latest_session = sessions[-1] if sessions else ()
    last_bar = latest_session[-1] if latest_session else None
    live_price = numeric("last", "marketPrice")
    price = live_price if live_price is not None else numeric("close")
    if price is None and last_bar is not None:
        price = float(last_bar.close)
    historical_previous_close = (
        float(sessions[-2][-1].close) if len(sessions) >= 2 else None
    )
    current_market_date = (now or datetime.now(timezone.utc)).astimezone(
        _US_MARKET_TIMEZONE
    ).date()
    latest_session_date = (
        _market_datetime(last_bar.time).date() if last_bar is not None else None
    )
    if (
        latest_session_date is not None
        and latest_session_date < current_market_date
        and live_price is None
    ):
        previous_close = historical_previous_close
        price = float(last_bar.close) if last_bar is not None else price
    else:
        previous_close = numeric("close", "previousClose") or historical_previous_close
    change_pct = (
        ((price - previous_close) / previous_close) * 100
        if price is not None and previous_close not in {None, 0.0}
        else None
    )
    current_bars = list(latest_session)
    session_volume = sum(float(bar.volume) for bar in current_bars) if bars else None
    reported_volume = numeric("volume")
    high = numeric("high")
    if high is None and current_bars:
        high = max(float(bar.high) for bar in current_bars)
    fields: dict[str, Any] = {
        "bid": numeric("bid"),
        "ask": numeric("ask"),
        "price": price,
        "close": previous_close,
        "change_pct": change_pct,
        "volume": reported_volume or session_volume,
        "sessionCumVolume": reported_volume or session_volume,
        "high_of_day": high,
        "float_shares": float_shares_from_snapshot(snapshot),
        **{
            key: snapshot[key]
            for key in ("sector", "industry", "subIndustry")
            if snapshot.get(key) not in {None, ""}
        },
    }
    if has_news is not None:
        fields["has_news"] = has_news
    return fields


def reusable_preview_fields(
    cache_item: Mapping[str, Any],
    *,
    now: datetime | None = None,
    snapshot_ttl: timedelta = timedelta(seconds=30),
) -> tuple[dict[str, Any], bool]:
    """Return cached fields and whether no refresh is required.

    Reference fields follow the persisted cache expiry. Point-in-time fields are
    only reusable for a short window even though they share the same row.
    """

    if not bool(cache_item.get("fresh")):
        return {}, False
    fields = dict(cache_item.get("fields") or {})
    fetched_at = _datetime_value(cache_item.get("fetchedAt"))
    current = now or datetime.now(timezone.utc)
    snapshot_fresh = fetched_at is not None and current - fetched_at <= snapshot_ttl
    has_snapshot_value = any(fields.get(key) is not None for key in POINT_IN_TIME_FIELD_KEYS)
    if (
        snapshot_fresh
        and has_snapshot_value
        and str(cache_item.get("status") or "READY") == "READY"
    ):
        return fields, True
    return (
        {key: value for key, value in fields.items() if key in REFERENCE_FIELD_KEYS},
        False,
    )


def merge_missing_reference_fields(
    target: Mapping[str, Any], source: Mapping[str, Any]
) -> dict[str, Any]:
    """Fill only missing slow-changing fields in a point-in-time snapshot."""

    merged = dict(target)
    for key in REFERENCE_FIELD_KEYS:
        if merged.get(key) is None and source.get(key) is not None:
            merged[key] = source[key]
    return merged


def _historical_sessions(
    bars: Sequence[HistoricalBar],
) -> list[tuple[HistoricalBar, ...]]:
    grouped: dict[str, list[HistoricalBar]] = {}
    for bar in sorted(bars, key=lambda item: _market_datetime(item.time)):
        session_id = _market_datetime(bar.time).date().isoformat()
        grouped.setdefault(session_id, []).append(bar)
    return [tuple(grouped[key]) for key in sorted(grouped)]


def _market_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_US_MARKET_TIMEZONE)


def _datetime_value(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
