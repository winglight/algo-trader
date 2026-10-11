"""Read selected session bounds from the active broker's contract-details feed.

No recurring clocks, business-day approximation or synthetic holidays. Calendar
failure is returned to the Risk supervisor, which blocks new exposure and emits
an observable diagnostic instead of promising a fill.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import time
import json
import asyncio
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class BrokerSessionCalendarError(ValueError):
    pass


def _local_boundary(value: str, day: str, zone: ZoneInfo) -> datetime:
    token = value.strip()
    if ":" in token:
        raw_day, clock = token.split(":", 1)
    else:
        raw_day, clock = day, token
    if len(raw_day) != 8 or len(clock) != 4 or not (raw_day + clock).isdigit():
        raise BrokerSessionCalendarError("BROKER_SESSION_BOUNDARY_INVALID")
    naive = datetime.strptime(raw_day + clock.replace("2400", "0000"), "%Y%m%d%H%M")
    if clock == "2400":
        naive += timedelta(days=1)
    local = naive.replace(tzinfo=zone)
    # Reject ambiguous/nonexistent local boundaries rather than choosing a
    # fold or silently normalizing a DST gap without broker evidence.
    if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != naive:
        raise BrokerSessionCalendarError("BROKER_SESSION_DST_GAP")
    if local.utcoffset() != naive.replace(tzinfo=zone, fold=1).utcoffset():
        raise BrokerSessionCalendarError("BROKER_SESSION_DST_AMBIGUOUS")
    return local.astimezone(UTC)


def parse_broker_session_windows(detail: Mapping[str, Any], *, session: str, symbol: str) -> list[dict[str, str]]:
    """Parse IB-style explicit dated hours, including CLOSED/early-close rows."""
    if session not in {"RTH", "ETH"}:
        raise BrokerSessionCalendarError("BROKER_SESSION_SELECTION_MISSING")
    zone_name = str(detail.get("timeZoneId") or "").strip()
    # Reject ambiguous US fixed-offset abbreviations, but accept valid IANA
    # aliases (for example CET/EST5EDT/GB-Eire) as well as Area/Location keys.
    if not zone_name or zone_name in {"EST", "MST", "HST"}:
        raise BrokerSessionCalendarError("BROKER_SESSION_TIMEZONE_INVALID")
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise BrokerSessionCalendarError("BROKER_SESSION_TIMEZONE_INVALID") from exc
    raw = detail.get("liquidHours" if session == "RTH" else "tradingHours")
    if not isinstance(raw, str) or not raw.strip():
        raise BrokerSessionCalendarError("BROKER_SESSION_HOURS_MISSING")
    rows: list[dict[str, str]] = []
    for segment in raw.split(";"):
        if not segment.strip():
            continue
        try:
            day, hours = segment.strip().split(":", 1)
            datetime.strptime(day, "%Y%m%d")
            if hours == "CLOSED":
                continue
            intervals = []
            for interval in hours.split(","):
                left, right = interval.split("-", 1)
                opened = _local_boundary(left, day, zone)
                closed = _local_boundary(right, day, zone)
                if opened >= closed:
                    raise BrokerSessionCalendarError("BROKER_SESSION_BOUNDARY_INVALID")
                intervals.append((opened, closed))
            intervals.sort()
            if not intervals or any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
                raise BrokerSessionCalendarError("BROKER_SESSION_BOUNDARY_INVALID")
            # Intraday trading pauses do not create a new overnight boundary.
            opened, closed = intervals[0][0], intervals[-1][1]
            rows.append({"symbol": symbol.upper(), "date": day,
                         "startTime": opened.isoformat(), "sessionOpen": opened.isoformat(),
                         "sessionClose": closed.isoformat(), "session": session,
                         "timezone": zone_name, "calendarSource": "broker_contract_details",
                         "sessionProfile": "BROKER_LIQUID_HOURS" if session == "RTH" else "BROKER_TRADING_HOURS"})
        except (ValueError, TypeError) as exc:
            if isinstance(exc, BrokerSessionCalendarError):
                raise
            raise BrokerSessionCalendarError("BROKER_SESSION_HOURS_INVALID") from exc
    rows.sort(key=lambda row: row["sessionOpen"])
    if any(a["sessionClose"] > b["sessionOpen"] for a, b in zip(rows, rows[1:])):
        raise BrokerSessionCalendarError("BROKER_SESSION_OVERLAP")
    if not rows:
        raise BrokerSessionCalendarError("BROKER_SESSION_CALENDAR_EMPTY")
    return rows


class BrokerSessionCalendar:
    def __init__(self, broker_client: Any) -> None:
        self.broker_client = broker_client
        self._cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, record: Any, symbol: str, timestamp: datetime) -> list[dict[str, str]]:
        metadata = record.get("metadata", {}) if isinstance(record, Mapping) else getattr(record, "metadata", {})
        sources = metadata.get("sessionCalendarSources") if isinstance(metadata, Mapping) else None
        matching = [row for row in sources or [] if isinstance(row, Mapping)
                    and str(row.get("symbol") or "").upper() == symbol.upper()]
        if not matching:
            raise BrokerSessionCalendarError("BROKER_SESSION_SOURCE_MISSING")
        # Multiple subscriptions may repeat the same selected source. Conflicting
        # sessions/contracts must be reconciled before trading, not guessed here.
        keys = {(row.get("session"), row.get("sessionProfile"), repr(sorted(dict(row.get("contractIdentity") or {}).items()))) for row in matching}
        if len(keys) != 1:
            raise BrokerSessionCalendarError("BROKER_SESSION_SOURCE_CONFLICT")
        source = matching[0]
        expected_profile = "BROKER_LIQUID_HOURS" if source.get("session") == "RTH" else "BROKER_TRADING_HOURS"
        if source.get("sessionProfile") not in (None, "", expected_profile):
            raise BrokerSessionCalendarError("BROKER_SESSION_PROFILE_MISMATCH: historical cash-RTH and broker liquid hours are distinct profiles")
        identity = dict(source.get("contractIdentity") or {})
        con_id = identity.get("conId", identity.get("con_id", identity.get("contractId", identity.get("contract_id"))))
        if con_id is not None:
            if isinstance(con_id, bool) or not str(con_id).isdigit() or int(con_id) <= 0:
                raise BrokerSessionCalendarError("BROKER_SESSION_CONTRACT_INVALID")
            identity["conId"] = int(con_id)
            for alias in ("con_id", "contractId", "contract_id"):
                identity.pop(alias, None)
        elif not (identity.get("localSymbol") and identity.get("exchange") and identity.get("secType")):
            raise BrokerSessionCalendarError("BROKER_SESSION_QUALIFIED_CONTRACT_REQUIRED")
        cache_key = json.dumps([symbol.upper(), source.get("session"), identity], sort_keys=True)
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < 30 and timestamp.tzinfo is not None:
                if timestamp.astimezone(UTC) <= datetime.fromisoformat(cached[1][-1]["sessionClose"]):
                    return [dict(row) for row in cached[1]]
            rows = await self._read_calendar(identity, con_id, source, symbol, timestamp)
            if cached:
                floor = timestamp.astimezone(UTC) - timedelta(days=30)
                prior = [row for row in cached[1] if floor <= datetime.fromisoformat(row["sessionClose"]) <= timestamp.astimezone(UTC)]
                # Fresh broker evidence replaces an old session with the same
                # opening boundary, including corrections to early-close data.
                merged = {row["sessionOpen"]: row for row in prior}
                merged.update({row["sessionOpen"]: row for row in rows})
                rows = sorted(merged.values(), key=lambda row: row["sessionOpen"])
            self._cache[cache_key] = (time.monotonic(), rows)
            return [dict(row) for row in rows]

    async def _read_calendar(self, identity, con_id, source, symbol, timestamp):
        details = await self.broker_client.request_contract_details(identity)
        matches = []
        for detail in details or []:
            if not isinstance(detail, Mapping) or not isinstance(detail.get("contract"), Mapping):
                continue
            actual = detail["contract"]
            actual_symbols = {str(actual.get(key) or "").strip().upper() for key in ("symbol", "localSymbol")}
            if symbol.upper() not in actual_symbols:
                continue
            if con_id is not None:
                if str(actual.get("conId")) != str(int(con_id)):
                    continue
            elif any(str(actual.get(key) or "") != str(identity[key]) for key in ("localSymbol", "exchange", "secType")):
                continue
            matches.append(detail)
        if len(matches) != 1:
            raise BrokerSessionCalendarError("BROKER_SESSION_CONTRACT_AMBIGUOUS")
        rows = parse_broker_session_windows(matches[0], session=str(source.get("session") or ""), symbol=symbol)
        if timestamp.tzinfo is None:
            raise BrokerSessionCalendarError("BROKER_SESSION_TIMESTAMP_INVALID")
        # The caller still evaluates each session/cutoff, including the closed
        # window. Expired feeds cannot silently authorize another trading day.
        if timestamp.astimezone(UTC) > datetime.fromisoformat(rows[-1]["sessionClose"]):
            raise BrokerSessionCalendarError("BROKER_SESSION_CALENDAR_EXPIRED")
        return rows
