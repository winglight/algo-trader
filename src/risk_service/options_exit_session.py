"""Use the native contract calendar to defer new closing orders when closed."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from algo_trader_broker_sdk.options_calendar import OptionEarlySession, intersect_early_option_sessions
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.schedule import NY, intraday_exit_day


EXIT_SESSION_CLOSED = 'EXIT_SESSION_CLOSED'
EXIT_SESSION_UNAVAILABLE = 'EXIT_SESSION_UNAVAILABLE'
EXIT_SESSION_EXPIRED = 'EXIT_SESSION_EXPIRED'
EXIT_SESSION_WAIT = {EXIT_SESSION_CLOSED, EXIT_SESSION_UNAVAILABLE}
EXIT_EXPIRY_SETTLEMENT_PENDING = 'EXIT_EXPIRY_SETTLEMENT_PENDING'
_CLOSED_DAY_REASONS = {'MARKET_CLOSED', 'CALENDAR_SESSION_CLOSED', 'NO_TRADING_SESSION', 'SESSION_CLOSED', 'NON_TRADING_DAY'}


def require_exit_not_expired(details):
    require(EXIT_SESSION_EXPIRED not in getattr(details, 'health_reasons', ()), EXIT_SESSION_EXPIRED,
            'The intraday exit expired. A new exit must be confirmed for the current session.')


def terminal_exit_reason(details, legs, *, day):
    if any(leg.contract.expiry < day for leg in legs):
        return EXIT_EXPIRY_SETTLEMENT_PENDING
    exit_day = intraday_exit_day(details)
    if exit_day is not None and exit_day < day:
        return EXIT_SESSION_EXPIRED
    return None


def owned_option_legs(details):
    owned = {leg.leg_id for leg in getattr(details.session, 'actual_legs', ()) if leg.signed_contracts}
    return [leg for leg in details.spec.legs if leg.leg_id in owned] if owned else []


@dataclass(frozen=True)
class CloseWindow:
    checked_until: datetime
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    closed_day: bool = False
    protection_at: datetime | None = None
    market_opens_at: datetime | None = None
    market_closes_at: datetime | None = None
    market_closed_day: bool = False
    early_open_at: datetime | None = None
    early_close_at: datetime | None = None

    def resume_at(self, now):
        local = now.astimezone(NY)
        if self.closed_day or self.closes_at is not None and self.closes_at <= now:
            return datetime.combine(local.date() + timedelta(days=1), time(), NY).astimezone(timezone.utc)
        if self.early_open_at is not None and now < self.early_close_at:
            return self.early_open_at if now < self.early_open_at else None
        return self.opens_at if self.opens_at is not None and now < self.opens_at else None


class ExitCalendar:
    def __init__(self, market):
        self.market = market
        self.windows = OrderedDict()

    def _key(self, details, legs, now):
        target = details.session.execution_target
        return (details.session.protection_session_id, target.expected_generation, now.astimezone(NY).date().isoformat(),
                tuple(sorted(leg.contract.contract_id for leg in legs)))

    def refresh_at(self, details, legs, *, now):
        local = now.astimezone(NY)
        refresh_time = time(7, 30) if details.session.execution_target.broker == 'IBKR' else time(8)
        premarket = datetime.combine(local.date(), refresh_time, NY).astimezone(timezone.utc)
        if now < premarket:
            return premarket
        window = self.windows.get(self._key(details, legs, now))
        if window is None:
            return now
        if window.closed_day or window.closes_at is not None and now >= window.closes_at:
            return datetime.combine(local.date() + timedelta(days=1), refresh_time, NY).astimezone(timezone.utc)
        if window.opens_at is None:
            return max(now, window.checked_until)
        return max(now, window.checked_until - timedelta(seconds=15))

    async def preload(self, details, legs, *, now):
        await self._window(details, legs, now=now, refresh=True)

    def market_boundary(self, details, legs, *, now):
        """Return the verified market pause and its next boundary, if available."""
        window = self.windows.get(self._key(details, legs, now))
        if window is None:
            return None, now
        if window.market_closed_day or window.market_closes_at is not None and now >= window.market_closes_at:
            tomorrow = now.astimezone(NY).date() + timedelta(days=1)
            return True, datetime.combine(tomorrow, time.min, NY).astimezone(timezone.utc)
        if window.early_open_at is not None and now < window.early_close_at:
            return (True, window.early_open_at) if now < window.early_open_at else (False, window.early_close_at)
        if window.market_opens_at is not None and now < window.market_opens_at:
            return True, window.market_opens_at
        if window.market_closes_at is not None:
            return False, window.market_closes_at
        return None, window.checked_until

    def closed_exit_reason(self, details, *, now):
        """Classify held expiry exposure or an outstanding exit from retained broker hours."""
        legs = owned_option_legs(details)
        if not legs:
            return None
        day = now.astimezone(NY).date()
        held_window = self.windows.get(self._key(details, legs, now))
        market_window = self.windows.get(self._key(details, details.spec.legs, now))
        held_passed_cutoff = held_window is not None and (
            held_window.market_closed_day or held_window.closes_at is not None and now >= held_window.closes_at)
        market_closed = market_window is not None and (
            market_window.market_closed_day or market_window.market_closes_at is not None and now >= market_window.market_closes_at)
        if held_passed_cutoff or market_closed:
            day += timedelta(days=1)
        reason = terminal_exit_reason(details, legs, day=day.isoformat())
        if reason == EXIT_SESSION_EXPIRED and not details.active_close_intent_id:
            return None
        return reason if reason not in details.health_reasons else None

    async def dispatch_wait(self, details, legs, *, now, cached_only=False):
        require_exit_not_expired(details)
        if not legs:
            return None
        def require_current(at):
            reason = terminal_exit_reason(details, legs, day=at.astimezone(NY).date().isoformat())
            if reason == EXIT_EXPIRY_SETTLEMENT_PENDING:
                raise OptionDomainError(reason,
                    'The last broker trading window ended. The remaining position awaits a native lifecycle event.')
            if reason == EXIT_SESSION_EXPIRED:
                raise OptionDomainError(reason, 'The intraday exit expired. A new exit must be confirmed for the current session.')

        require_current(now)
        window = self.windows.get(self._key(details, legs, now)) if cached_only else await self._window(details, legs, now=now)
        if window is None:
            return EXIT_SESSION_UNAVAILABLE, max(now + timedelta(seconds=1), self.refresh_at(details, legs, now=now))
        now = max(now, datetime.now(timezone.utc))
        resume = window.resume_at(now)
        require_current(resume or now)
        if resume is not None:
            return EXIT_SESSION_CLOSED, resume
        if window.opens_at is None or window.closes_at is None or now >= window.checked_until:
            retry = window.checked_until if now < window.checked_until else now + timedelta(seconds=15)
            return EXIT_SESSION_UNAVAILABLE, retry
        return None

    async def expiry_deadline(self, details, legs, *, now, cached_only=False):
        expiry = min((leg.contract.expiry for leg in legs), default=None)
        day = now.astimezone(NY).date().isoformat()
        if expiry is None or expiry > day:
            return None, None
        if expiry < day:
            midnight = datetime.combine(date.fromisoformat(expiry) + timedelta(days=1), time.min, NY).astimezone(timezone.utc)
            return None, midnight
        window = self.windows.get(self._key(details, legs, now)) if cached_only else await self._window(details, legs, now=now)
        return (window.protection_at, window.closes_at) if window is not None else (None,None)

    async def _window(self, details, legs, *, now, refresh=False):
        client = self.market
        read = getattr(client, 'calendar', None)
        if read is None:
            return CloseWindow(now + timedelta(seconds=15))
        target = details.session.execution_target
        day = now.astimezone(NY).date().isoformat()
        ids = {leg.leg_id for leg in legs}
        key = self._key(details, legs, now)
        window = self.windows.get(key)
        if window is not None:
            if not refresh and (window.resume_at(now) is not None or now < window.checked_until):
                self.windows.move_to_end(key)
                return window
        previous = window
        query = OptionMarketCalendarQuery(context=target, legs=legs, trade_date=day,
            bindings=[binding for binding in details.spec.bindings if binding.leg_id in ids])
        window = CloseWindow(now + timedelta(seconds=15))
        try:
            async with asyncio.timeout(12 if refresh else 2):
                native = await read(query)
            now = datetime.now(timezone.utc)
            if now.astimezone(NY).date().isoformat() != day:
                return CloseWindow(now)
            checked_until = min(utc_datetime(native.expires_at),
                                utc_datetime(native.calendar.get('expires_at', native.expires_at)))
            sessions = native.calendar['sessions']
            reasons = set(getattr(native, 'reason_codes', ()))
            if utc_datetime(native.calendar['observed_at']) <= now < checked_until:
                if any(not row['is_trading_day'] and set(row.get('reason_codes', ())) <= _CLOSED_DAY_REASONS
                       for row in sessions):
                    window = CloseWindow(checked_until, closed_day=True, market_closed_day=reasons <= _CLOSED_DAY_REASONS and all(
                        not row['is_trading_day'] and set(row.get('reason_codes', ())) <= _CLOSED_DAY_REASONS
                        for row in sessions))
                elif reasons <= {'ENTRY_WINDOW_CLOSED'} and sessions and all(row['is_trading_day'] and not row.get('reason_codes')
                       and row.get('session_open_at') and row.get('session_close_at') and row.get('broker_close_cutoff_at')
                       for row in sessions):
                    opens = max(utc_datetime(row['session_open_at']) for row in sessions)
                    closes = min(utc_datetime(row[key]) for row in sessions for key in ('session_close_at','broker_close_cutoff_at'))
                    # Match the calendar's existing 15-minute exit defaults.
                    protection = max(opens, min(utc_datetime(row[key]) - timedelta(seconds=buffer)
                        for row in sessions for key, buffer in (('session_close_at', query.close_buffer_seconds),
                                                               ('broker_close_cutoff_at', query.broker_buffer_seconds))))
                    early = None
                    if target.broker == 'IBKR':
                        early = intersect_early_option_sessions(
                            OptionEarlySession(**row['early_session']) if row.get('early_session') else None
                            for row in sessions
                        )
                    window = CloseWindow(checked_until, opens, closes, closed_day=opens >= closes,
                        protection_at=protection if opens < closes else None,
                        market_opens_at=min(utc_datetime(row['session_open_at']) for row in sessions),
                        market_closes_at=max(utc_datetime(row['session_close_at']) for row in sessions),
                        early_open_at=early[0] if early else None,
                        early_close_at=early[1] if early else None)
        except (TimeoutError, ConnectionError, OSError):
            pass
        except OptionDomainError as error:
            if error.code in {'EXECUTION_TARGET_CHANGED','CONTRACT_BINDING_CHANGED','CALENDAR_RESPONSE_INVALID'}:
                raise
            # No calendar decision can grant order authority. Existing Market
            # and Orders evidence checks still apply if this read is unavailable.
        if client is not self.market:
            return CloseWindow(now)
        if previous is not None and window.opens_at is None and not window.closed_day:
            # Retain the verified market hours through an outage. Stale
            # calendar evidence still cannot authorize a new order.
            if now < previous.checked_until:
                window = previous
            else:
                window = CloseWindow(window.checked_until, closes_at=previous.closes_at,
                    protection_at=previous.protection_at,
                    market_opens_at=previous.market_opens_at, market_closes_at=previous.market_closes_at,
                    market_closed_day=previous.market_closed_day, early_open_at=previous.early_open_at,
                    early_close_at=previous.early_close_at)
        self.windows[key] = window
        self.windows.move_to_end(key)
        if len(self.windows) > 256:
            self.windows.popitem(last=False)
        return window
