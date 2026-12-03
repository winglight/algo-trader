"""Use the native contract calendar to defer new closing orders when closed."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.schedule import NY


EXIT_SESSION_CLOSED = 'EXIT_SESSION_CLOSED'
_CLOSED_DAY_REASONS = {'MARKET_CLOSED', 'CALENDAR_SESSION_CLOSED', 'NO_TRADING_SESSION', 'SESSION_CLOSED', 'NON_TRADING_DAY'}


@dataclass(frozen=True)
class CloseWindow:
    checked_until: datetime
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    closed_day: bool = False

    def resume_at(self, now):
        local = now.astimezone(NY)
        if self.closed_day or self.closes_at is not None and self.closes_at <= now:
            return datetime.combine(local.date() + timedelta(days=1), time(), NY).astimezone(timezone.utc)
        return self.opens_at if self.opens_at is not None and now < self.opens_at else None


class ExitCalendar:
    def __init__(self, market):
        self.market = market
        self.windows = OrderedDict()

    async def resume_at(self, details, legs, *, now):
        read = getattr(self.market, 'calendar', None)
        if read is None or not legs:
            return None
        target = details.session.execution_target
        day = now.astimezone(NY).date().isoformat()
        ids = {leg.leg_id for leg in legs}
        key = (details.session.protection_session_id, target.expected_generation, day,
               tuple(sorted(leg.contract.contract_id for leg in legs)))
        window = self.windows.get(key)
        if window is not None:
            planned = window.resume_at(now)
            if planned is not None or now < window.checked_until:
                self.windows.move_to_end(key)
                return planned
        query = OptionMarketCalendarQuery(context=target, legs=legs, trade_date=day,
            bindings=[binding for binding in details.spec.bindings if binding.leg_id in ids])
        window = CloseWindow(now + timedelta(seconds=15))
        try:
            async with asyncio.timeout(2):
                native = await read(query)
            now = datetime.now(timezone.utc)
            if now.astimezone(NY).date().isoformat() != day:
                return None
            checked_until = utc_datetime(native.expires_at)
            sessions = native.calendar['sessions']
            if utc_datetime(native.calendar['observed_at']) <= now < checked_until:
                if any(not row['is_trading_day'] and set(row.get('reason_codes', ())) <= _CLOSED_DAY_REASONS
                       for row in sessions):
                    window = CloseWindow(checked_until, closed_day=True)
                elif sessions and all(row['is_trading_day'] and not row.get('reason_codes')
                       and row.get('session_open_at') and row.get('session_close_at') and row.get('broker_close_cutoff_at')
                       for row in sessions):
                    opens = max(utc_datetime(row['session_open_at']) for row in sessions)
                    closes = min(utc_datetime(row[key]) for row in sessions for key in ('session_close_at','broker_close_cutoff_at'))
                    window = CloseWindow(checked_until, opens, closes, closed_day=opens >= closes)
        except TimeoutError:
            pass
        except OptionDomainError as error:
            if error.code in {'EXECUTION_TARGET_CHANGED','CONTRACT_BINDING_CHANGED','CALENDAR_RESPONSE_INVALID'}:
                raise
            # No calendar decision can grant order authority. Existing Market
            # and Orders evidence checks still apply if this read is unavailable.
        self.windows[key] = window
        self.windows.move_to_end(key)
        if len(self.windows) > 256:
            self.windows.popitem(last=False)
        return window.resume_at(now)
