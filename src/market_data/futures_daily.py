"""Session bounds for IB daily CME equity index futures bars."""

from datetime import UTC, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.market_data.futures_contracts import INDEX_FUTURE_ROOTS
from ati_shared_sdk.common.market_hours import DEFAULT_MARKET_TIMEZONE

_EASTERN = ZoneInfo(DEFAULT_MARKET_TIMEZONE)


def is_cme_index_daily(symbol: str, timeframe: str) -> bool:
    token = symbol.strip().upper().removeprefix("FUT:")
    root = re.sub(r"[HMUZ]\d{1,4}$", "", token)
    return timeframe.removeprefix("bar_") == "1d" and root in INDEX_FUTURE_ROOTS


def cme_index_daily_session(label: datetime) -> tuple[datetime, datetime]:
    # IB dates a daily bar by the day on which its session ends. The label is
    # midnight New York time, even when the bar starts the previous evening.
    trading_date = label.astimezone(_EASTERN).date()
    start = datetime.combine(trading_date - timedelta(days=1), time(18), _EASTERN)
    end = datetime.combine(trading_date, time(17), _EASTERN)
    return start.astimezone(UTC), end.astimezone(UTC)
