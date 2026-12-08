"""Use the native contract calendar to defer new closing orders when closed."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.schedule import NY, intraday_exit_day


EXIT_SESSION_CLOSED = 'EXIT_SESSION_CLOSED'
EXIT_SESSION_UNAVAILABLE = 'EXIT_SESSION_UNAVAILABLE'
EXIT_SESSION_EXPIRED = 'EXIT_SESSION_EXPIRED'
EXIT_SESSION_WAIT = {EXIT_SESSION_CLOSED, EXIT_SESSION_UNAVAILABLE}
EXIT_EXPIRY_SETTLEMENT_PENDING = 'EXIT_EXPIRY_SETTLEMENT_PENDING'
_CLOSED_DAY_REASONS = {'MARKET_CLOSED', 'CALENDAR_SESSION_CLOSED', 'NO_TRADING_SESSION', 'SESSION_CLOSED', 'NON_TRADING_DAY'}


@dataclass(frozen=True)
class CloseWindow:
    checked_until: datetime
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    closed_day: bool = False
    protection_at: datetime | None = None

    def resume_at(self, now):
        local = now.astimezone(NY)
        if self.closed_day or self.closes_at is not None and self.closes_at <= now:
            return datetime.combine(local.date() + timedelta(days=1), time(), NY).astimezone(timezone.utc)
        return self.opens_at if self.opens_at is not None and now < self.opens_at else None


class ExitCalendar:
    def __init__(self, market):
        self.market = market
        self.windows = OrderedDict()

    async def dispatch_wait(self, details, legs, *, now):
        if not legs:
            return None
        expiry = min(leg.contract.expiry for leg in legs)
        day = now.astimezone(NY).date().isoformat()
        exit_day = intraday_exit_day(details)

        def checked_resume(resume):
            if expiry < day or (resume is not None and expiry < resume.astimezone(NY).date().isoformat()):
                raise OptionDomainError(EXIT_EXPIRY_SETTLEMENT_PENDING,
                    'A closing leg is past its last broker trading window. Reconcile the original exposure with the native lifecycle.')
            if exit_day is not None and (exit_day < day or
                    (resume is not None and exit_day < resume.astimezone(NY).date().isoformat())):
                raise OptionDomainError(EXIT_SESSION_EXPIRED,
                    'The intraday exit expired. A new exit must be confirmed for the current session.')
            return resume

        checked_resume(None)
        window = await self._window(details, legs, now=now)
        now = max(now, datetime.now(timezone.utc))
        day = now.astimezone(NY).date().isoformat()
        resume = checked_resume(window.resume_at(now))
        if resume is not None:
            return EXIT_SESSION_CLOSED, resume
        if window.opens_at is None or window.closes_at is None or now >= window.checked_until:
            retry = window.checked_until if now < window.checked_until else now + timedelta(seconds=15)
            return EXIT_SESSION_UNAVAILABLE, retry
        return None

    async def expiry_deadline(self, details, legs, *, now):
        expiry = min((leg.contract.expiry for leg in legs), default=None)
        day = now.astimezone(NY).date().isoformat()
        if expiry is None or expiry > day:
            return None, None
        if expiry < day:
            midnight = datetime.combine(date.fromisoformat(expiry) + timedelta(days=1), time.min, NY).astimezone(timezone.utc)
            return None, midnight
        window = await self._window(details, legs, now=now)
        return window.protection_at, window.closes_at

    async def _window(self, details, legs, *, now):
        client = self.market
        read = getattr(client, 'calendar', None)
        if read is None:
            return CloseWindow(now + timedelta(seconds=15))
        target = details.session.execution_target
        day = now.astimezone(NY).date().isoformat()
        ids = {leg.leg_id for leg in legs}
        key = (details.session.protection_session_id, target.expected_generation, day,
               tuple(sorted(leg.contract.contract_id for leg in legs)))
        window = self.windows.get(key)
        if window is not None:
            if window.resume_at(now) is not None or now < window.checked_until:
                self.windows.move_to_end(key)
                return window
        previous = window
        query = OptionMarketCalendarQuery(context=target, legs=legs, trade_date=day,
            bindings=[binding for binding in details.spec.bindings if binding.leg_id in ids])
        window = CloseWindow(now + timedelta(seconds=15))
        try:
            async with asyncio.timeout(2):
                native = await read(query)
            now = datetime.now(timezone.utc)
            if now.astimezone(NY).date().isoformat() != day:
                return CloseWindow(now)
            checked_until = utc_datetime(native.expires_at)
            sessions = native.calendar['sessions']
            reasons = set(getattr(native, 'reason_codes', ()))
            if utc_datetime(native.calendar['observed_at']) <= now < checked_until:
                if any(not row['is_trading_day'] and set(row.get('reason_codes', ())) <= _CLOSED_DAY_REASONS
                       for row in sessions):
                    window = CloseWindow(checked_until, closed_day=True)
                elif reasons <= {'ENTRY_WINDOW_CLOSED'} and sessions and all(row['is_trading_day'] and not row.get('reason_codes')
                       and row.get('session_open_at') and row.get('session_close_at') and row.get('broker_close_cutoff_at')
                       for row in sessions):
                    opens = max(utc_datetime(row['session_open_at']) for row in sessions)
                    closes = min(utc_datetime(row[key]) for row in sessions for key in ('session_close_at','broker_close_cutoff_at'))
                    # Match the calendar's existing 15-minute exit defaults.
                    protection = max(opens, min(utc_datetime(row[key]) - timedelta(seconds=buffer)
                        for row in sessions for key, buffer in (('session_close_at', query.close_buffer_seconds),
                                                               ('broker_close_cutoff_at', query.broker_buffer_seconds))))
                    window = CloseWindow(checked_until, opens, closes, closed_day=opens >= closes,
                        protection_at=protection if opens < closes and not reasons else None)
        except (TimeoutError, ConnectionError, OSError):
            pass
        except OptionDomainError as error:
            if error.code in {'EXECUTION_TARGET_CHANGED','CONTRACT_BINDING_CHANGED','CALENDAR_RESPONSE_INVALID'}:
                raise
            # No calendar decision can grant order authority. Existing Market
            # and Orders evidence checks still apply if this read is unavailable.
        if client is not self.market:
            return CloseWindow(now)
        if previous is not None and previous.protection_at is not None and window.opens_at is None and not window.closed_day:
            # Keep a previously verified same-day time trigger during a source
            # outage; it cannot itself authorize a native send.
            window = CloseWindow(window.checked_until, protection_at=previous.protection_at)
        self.windows[key] = window
        self.windows.move_to_end(key)
        if len(self.windows) > 256:
            self.windows.popitem(last=False)
        return window
