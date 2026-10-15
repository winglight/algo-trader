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


class BrokerSessionCalendarError(ValueError):
    pass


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
        identity = dict(source.get("contractIdentity") or {})
        if not identity:
            raise BrokerSessionCalendarError("BROKER_SESSION_QUALIFIED_CONTRACT_REQUIRED")
        if timestamp.tzinfo is None:
            raise BrokerSessionCalendarError("BROKER_SESSION_TIMESTAMP_INVALID")
        cache_key = json.dumps([symbol.upper(), source.get("session"), identity], sort_keys=True)
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < 30 and timestamp.tzinfo is not None:
                if timestamp.astimezone(UTC) <= datetime.fromisoformat(cached[1][-1]["sessionClose"]):
                    return [dict(row) for row in cached[1]]
            rows = await self._read_calendar(identity, source, symbol, timestamp)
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

    def invalidate(self):
        self._cache.clear()

    async def _read_calendar(self, identity, source, symbol, timestamp):
        from ati_shared_sdk.common.session_risk import session_calendar
        from algo_trader_broker_sdk.errors import BrokerError
        try:
            rows = await self.broker_client.request_session_calendar(identity,symbol=symbol,
                session=str(source.get("session") or ""),session_profile=source.get('sessionProfile'),
                timestamp=timestamp)
        except BrokerError as exc:
            raise BrokerSessionCalendarError(str(exc)) from exc
        if not isinstance(rows,list) or not rows:
            raise BrokerSessionCalendarError('BROKER_SESSION_CALENDAR_EMPTY')
        if any(not isinstance(row,Mapping) or row.get('symbol') != symbol.upper()
               or row.get('session') != source.get('session') for row in rows):
            raise BrokerSessionCalendarError('BROKER_SESSION_RESPONSE_SCOPE_MISMATCH')
        if source.get('sessionProfile') and any(row.get('sessionProfile') != source['sessionProfile'] for row in rows):
            raise BrokerSessionCalendarError('BROKER_SESSION_PROFILE_MISMATCH')
        calendar = session_calendar(rows,symbol=symbol)
        if timestamp.astimezone(UTC) > calendar.sessions[-1].closed:
            raise BrokerSessionCalendarError('BROKER_SESSION_CALENDAR_EXPIRED')
        return [dict(row) for row in rows]
