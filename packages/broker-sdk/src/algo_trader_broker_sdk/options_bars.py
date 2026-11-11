"""Optional native option-bar stream contract, independent of quote permission."""
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from .options import (OptionDTO, OptionScope, BrokerOptionBinding, OptionBar,
                      OptionQuoteLease, OptionQuoteLeaseControl, check, timestamp)
from .options_calendar import OptionCalendar
from .errors import BrokerCapabilityError


def bar_scope(request):
    return OptionScope(**{field.name: getattr(request, field.name) for field in fields(OptionScope)})


@dataclass(frozen=True, slots=True)
class OptionBarSubscription(OptionScope):
    bindings: tuple[BrokerOptionBinding, ...]
    feed: str
    timeframe: str
    owner_id: str
    lease_seconds: int

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(1 <= len(self.bindings) <= 100, 'Bars require 1..100 exact bindings')
        check(len({b.canonical_id for b in self.bindings}) == len(self.bindings), 'Duplicate bar binding')
        check(all(b.account_scope == self.account and b.environment == self.environment for b in self.bindings), 'Bar binding scope differs')
        check(bool(self.feed.strip()) and self.timeframe == '1Min', 'An explicit native feed and 1Min timeframe are required')
        check(0 < len(self.owner_id.strip()) <= 256 and 1 <= self.lease_seconds <= 300, 'Invalid bar lease owner or TTL')


@dataclass(frozen=True, slots=True)
class OptionBarStreamCapability(OptionDTO):
    scope: OptionScope
    status: Literal['IMPLEMENTED', 'UNSUPPORTED', 'UNKNOWN', 'DENIED', 'TEMPORARILY_UNAVAILABLE']
    feeds: tuple[str, ...]
    timeframes: tuple[str, ...]
    observed_at: str
    expires_at: str
    reason_codes: tuple[str, ...]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(timestamp(self.observed_at) < timestamp(self.expires_at), 'Invalid bar capability lifetime')
        check(all(value.strip() for value in (*self.feeds, *self.timeframes, *self.reason_codes)), 'Empty capability item')
        check(self.status != 'IMPLEMENTED' or bool(self.feeds) and bool(self.timeframes), 'Implemented capability must advertise native streams')

    def require_subscription(self, request, now):
        check(self.scope == bar_scope(request), 'Bar capability changed scope')
        check(now.tzinfo is not None and timestamp(self.observed_at) <= now < timestamp(self.expires_at), 'Bar capability expired')
        if self.status != 'IMPLEMENTED':
            raise BrokerCapabilityError('Native option bar stream is not available', code='OPTION_BAR_STREAM_' + self.status)
        check(request.feed in self.feeds and request.timeframe in self.timeframes, 'Native bar feed or timeframe is not advertised')


@dataclass(frozen=True, slots=True)
class OptionBarUpdate(OptionDTO):
    scope: OptionScope
    binding: BrokerOptionBinding
    feed: str
    timeframe: str
    bar: OptionBar
    source: str
    received_at: str
    calendar: OptionCalendar
    is_snapshot: bool

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(self.binding.account_scope == self.scope.account and self.binding.environment == self.scope.environment, 'Bar update changed account')
        check(self.bar.canonical_id == self.binding.canonical_id, 'Bar update changed economic contract')
        check(bool(self.feed.strip()) and self.timeframe == '1Min' and bool(self.source.strip()), 'Native bar provenance is required')
        received = timestamp(self.received_at)
        check(timestamp(self.bar.time) <= received, 'Native bar timestamp is in the future')
        check(self.calendar.scope == self.scope, 'Native calendar changed account')
        check(timestamp(self.calendar.observed_at) <= received < timestamp(self.calendar.expires_at), 'Native calendar is stale at receipt')
        check(any(s.canonical_id == self.bar.canonical_id for s in self.calendar.sessions), 'Native calendar omitted bar contract')
        # Initial history may cover earlier dates. A live update must carry the
        # calendar for that native bar's session, never a synthetic wall clock bar.
        if not self.is_snapshot:
            check(timestamp(self.bar.time).astimezone(ZoneInfo(self.calendar.timezone)).date().isoformat() == self.calendar.trade_date,
                  'Live native bar differs from calendar date')


@dataclass(frozen=True, slots=True)
class OptionBarLease(OptionQuoteLease):
    pass


@dataclass(frozen=True, slots=True)
class OptionBarLeaseControl(OptionQuoteLeaseControl):
    pass


def validate_bar_update(request, update):
    check(type(update) is OptionBarUpdate, 'Expected native option bar update')
    update.__post_init__()
    check(update.scope == bar_scope(request) and update.binding in request.bindings
          and update.feed == request.feed and update.timeframe == request.timeframe,
          'Bar differs from exact subscription scope, binding, feed or timeframe')
    return update
