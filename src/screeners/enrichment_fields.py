"""Shared Screener field enrichment helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, time, timezone
from typing import Any
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from algo_trader_broker_sdk.dto import HistoricalBar
from ati_shared_sdk.common.market_hours import is_us_equity_trading_day
_MARKET_TIMEZONE = ZoneInfo("America/New_York")
_MAX_FUNDAMENTAL_REPORT_BYTES = 2 * 1024 * 1024
_FLOAT_KEYS = frozenset({"float", "floatshares", "sharesfloat", "totalfloat"})


def float_shares_from_snapshot(snapshot: Mapping[str, Any]) -> float | None:
    """Read an explicit float-shares value without using a market-cap proxy."""
    direct = _positive_number(snapshot.get("float_shares") or snapshot.get("floatShares"))
    if direct is not None:
        return direct
    ratios = snapshot.get("fundamentalRatios")
    if not isinstance(ratios, Mapping):
        return None
    for key, value in ratios.items():
        if _normalized_key(key) in _FLOAT_KEYS:
            parsed = _positive_number(value)
            if parsed is not None:
                return parsed
    return None


def float_shares_from_fundamental_report(content: str) -> float | None:
    """Extract Reuters ``TotalFloat`` from an IB ReportSnapshot XML payload."""
    encoded = content.encode("utf-8", errors="ignore")
    if not encoded or len(encoded) > _MAX_FUNDAMENTAL_REPORT_BYTES:
        return None
    try:
        root = ElementTree.fromstring(encoded)
    except ElementTree.ParseError:
        return None
    for node in root.iter():
        for key, value in node.attrib.items():
            if _normalized_key(key) in _FLOAT_KEYS:
                parsed = _positive_number(value)
                if parsed is not None:
                    return parsed
        if _normalized_key(node.tag.rsplit("}", 1)[-1]) in _FLOAT_KEYS:
            parsed = _positive_number(node.text)
            if parsed is not None:
                return parsed
    return None


def build_formula_rows(
    symbol: str,
    bars: Sequence[HistoricalBar],
    *,
    current_fields: Mapping[str, Any] | None = None,
    evaluation_at: datetime | None = None,
    baseline_sessions: int = 20,
) -> list[dict[str, Any]]:
    """Build formula rows and fill missing same-time RVOL comparison buckets.

    IB omits five-minute bars with no trades. Relative-volume comparison must
    therefore use cumulative volume *as of* the current market-time bucket,
    carrying zero/last volume through a missing bar instead of requiring an
    exact bar in every prior session.
    """
    rows: list[dict[str, Any]] = []
    cumulative: dict[str, float] = {}
    for bar in sorted(bars, key=lambda item: _as_utc(item.time)):
        timestamp = _as_utc(bar.time)
        market_timestamp = timestamp.astimezone(_MARKET_TIMEZONE)
        session_id = market_timestamp.date().isoformat()
        cumulative[session_id] = cumulative.get(session_id, 0.0) + float(bar.volume)
        rows.append(
            {
                "symbol": symbol,
                "timestamp": timestamp.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "sessionCumVolume": cumulative[session_id],
                "sessionId": session_id,
                "sessionBucket": market_timestamp.strftime("%H:%M"),
            }
        )
    if current_fields is None:
        return rows

    evaluated_at = _as_utc(evaluation_at or datetime.now(timezone.utc))
    market_now = evaluated_at.astimezone(_MARKET_TIMEZONE)
    observed_dates = sorted(
        {datetime.fromisoformat(str(row["sessionId"])).date() for row in rows}
    )
    if observed_dates and (
        abs((market_now.date() - observed_dates[-1]).days) > 3
        or not is_us_equity_trading_day(observed_dates[-1])
    ):
        # Deterministic historical/backfill evaluations should anchor to their
        # own last bar rather than the wall clock running the worker or test.
        market_now = _as_utc(max(bars, key=lambda item: _as_utc(item.time)).time).astimezone(
            _MARKET_TIMEZONE
        )
    bucket_minute = (market_now.minute // 5) * 5
    bucket_time = time(
        hour=min(max(market_now.hour, 4), 20),
        minute=(0 if market_now.hour >= 20 else bucket_minute),
    )
    bucket_key = bucket_time.strftime("%H:%M")
    current_date = market_now.date()
    session_dates = [value for value in observed_dates if value <= current_date]
    if current_date not in session_dates:
        session_dates.append(current_date)
    session_dates = session_dates[-(baseline_sessions + 1) :]

    by_session: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_session.setdefault(str(row["sessionId"]), []).append(row)
    sampled_rows: list[dict[str, Any]] = []
    for session_date in session_dates:
        session_id = session_date.isoformat()
        session_rows = by_session.get(session_id, [])
        comparable = [row for row in session_rows if str(row["sessionBucket"]) <= bucket_key]
        base = dict(comparable[-1] if comparable else session_rows[0] if session_rows else {})
        session_volume = (
            current_fields.get("sessionCumVolume")
            if session_date == current_date
            else comparable[-1].get("sessionCumVolume") if comparable
            else 0.0
        )
        local_timestamp = datetime.combine(session_date, bucket_time, _MARKET_TIMEZONE)
        base.update(
            {
                "symbol": symbol,
                "timestamp": local_timestamp.astimezone(timezone.utc).isoformat(),
                "sessionId": session_id,
                "sessionBucket": bucket_key,
                "sessionCumVolume": session_volume,
            }
        )
        if session_date == current_date:
            base.update(
                {key: value for key, value in current_fields.items() if value is not None}
            )
        sampled_rows.append(base)
    return sampled_rows


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _normalized_key(value: Any) -> str:
    return "".join(character for character in str(value).casefold() if character.isalnum())


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


__all__ = [
    "build_formula_rows",
    "float_shares_from_fundamental_report",
    "float_shares_from_snapshot",
]
