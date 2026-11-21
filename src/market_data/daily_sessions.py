"""Session-aligned daily candles for IB charts."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, time, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker import HistoricalBar
from ati_shared_sdk.common.market_hours import is_market_open, is_us_equity_trading_day

from .futures_daily import cme_index_daily_session, is_cme_index_daily

_EASTERN = ZoneInfo("America/New_York")
_US_STOCK_EXCHANGES = {"", "SMART", "NASDAQ", "NYSE", "ARCA", "AMEX", "BATS", "IEX", "ISLAND"}
DailySession = Callable[[datetime], tuple[datetime, datetime] | None]


def native_daily_session(
    symbol: str,
    timeframe: str,
    *,
    sec_type: str,
    exchange: str | None,
    currency: str | None,
    use_rth: bool,
) -> DailySession | None:
    if timeframe.removeprefix("bar_") != "1d":
        return None
    if not use_rth and is_cme_index_daily(symbol, timeframe):
        return cme_index_daily_session
    if sec_type == "STK" and (exchange or "") in _US_STOCK_EXCHANGES and currency in (None, "", "USD"):
        return partial(_us_equity_daily_session, use_rth=use_rth)
    return None


def _us_equity_daily_session(label: datetime, *, use_rth: bool) -> tuple[datetime, datetime] | None:
    day = label.astimezone(_EASTERN).date()
    if not is_us_equity_trading_day(day):
        return None
    regular_afternoon = datetime.combine(day, time(14), _EASTERN)
    early_close = not is_market_open(regular_afternoon, sec_type="STK")
    opened = time(9, 30) if use_rth else time(4)
    closed = time(13 if early_close else 16) if use_rth else time(17 if early_close else 20)
    return (
        datetime.combine(day, opened, _EASTERN).astimezone(UTC),
        datetime.combine(day, closed, _EASTERN).astimezone(UTC),
    )


def paxos_daily_session(stamp: datetime) -> tuple[datetime, datetime, datetime] | None:
    """Return the daily label and bounds for a Paxos trade, including weekends."""
    local = stamp.astimezone(_EASTERN)
    day = local.date()
    if local.time() >= time(16, 1):
        day += timedelta(days=1)
    elif local.time() >= time(16):
        return None
    return (
        datetime.combine(day, time(), _EASTERN).astimezone(UTC),
        datetime.combine(day - timedelta(days=1), time(16, 1), _EASTERN).astimezone(UTC),
        datetime.combine(day, time(16), _EASTERN).astimezone(UTC),
    )


def is_paxos_daily(timeframe: str, sec_type: str, exchange: str | None) -> bool:
    return timeframe == "bar_1d" and sec_type == "CRYPTO" and exchange == "PAXOS"


def paxos_native_day_is_closed(label: datetime, *, as_of: datetime) -> bool:
    # The provider can label its active Friday-to-Monday aggregate as Monday.
    # Its date label is neither a safe close timestamp nor a chart session.
    day = label.astimezone(_EASTERN).date()
    return as_of >= datetime.combine(day, time(16), _EASTERN)


def aggregate_paxos_days(bars: Iterable[HistoricalBar], *, as_of: datetime) -> list[dict[str, Any]]:
    """Regroup IB's hourly AGGTRADES bars by the actual daily session."""
    sessions = defaultdict(dict)
    for bar in bars:
        stamp = bar.time
        session = paxos_daily_session(stamp)
        if session is not None and stamp <= as_of:
            sessions[session][stamp] = bar

    result = []
    for index, ((label, opened, closed), rows) in enumerate(sorted(sessions.items())):
        # The requested lookback can start partway through its first session.
        if index == 0 and opened not in rows:
            continue
        ordered = [rows[stamp] for stamp in sorted(rows)]
        result.append({
            "timestamp": label.isoformat(),
            "start": opened.isoformat(),
            "end": closed.isoformat(),
            "is_closed": as_of >= closed,
            "open": float(ordered[0].open),
            "high": max(float(bar.high) for bar in ordered),
            "low": min(float(bar.low) for bar in ordered),
            "close": float(ordered[-1].close),
            "volume": sum(float(bar.volume) for bar in ordered),
        })
    return result
