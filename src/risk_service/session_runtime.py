"""Strategy session protection from financial changes and native calendar cutoffs."""
import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime, timezone

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.session_risk import (
    SessionPolicyError, session_calendar, session_cutoff, normalize_no_overnight_params,
)
from .spec_runtime import no_overnight_rules, _record_symbols

LOGGER = logging.getLogger(__name__)


class SessionRiskRuntime:
    def __init__(self, service, signals):
        self.service, self.signals = service, signals
        self.timers = {}
        service._session_runtime = self

    def notify(self):
        self.signals.notify('risk.strategy.policy')

    async def process(self, keys=None):
        try:
            if keys is None:
                invalidate = getattr(getattr(self.service,'_session_calendar_loader',None),'invalidate',None)
                if callable(invalidate):
                    invalidate()
            await self.service.enforce_no_overnight_positions(discover=True)
            await self._prepare_deadlines()
        finally:
            self.arm()

    async def _prepare_deadlines(self):
        # The position sweep refreshes calendars only for held instruments or
        # pending orders. A newly registered flat strategy also needs its next
        # cutoff, before the first order. Use only its qualified broker source.
        registry = self.service._spec_runtime_registry
        if registry is None or getattr(self.service, "_session_calendar_loader", None) is None:
            return
        for record in tuple(registry.records()):
            if not no_overnight_rules(record):
                continue
            for symbol in _record_symbols(record):
                sources = record.metadata.get("sessionCalendarSources") or []
                if not any(isinstance(row, Mapping) and row.get("symbol") == symbol
                           and row.get("contractIdentity") for row in sources):
                    continue
                now = datetime.now(timezone.utc)
                try:
                    windows = session_calendar(record.metadata.get("sessionWindows"), symbol=symbol)
                except SessionPolicyError:
                    pass
                else:
                    if any(window.closed > now for window in windows.sessions):
                        continue
                await self.service.refresh_session_calendar(record, symbol, now)

    def arm(self):
        registry = self.service._spec_runtime_registry
        now, wanted = datetime.now(timezone.utc), set()
        for record in registry.records() if registry is not None else ():
            for rule in no_overnight_rules(record):
                for symbol in _record_symbols(record):
                    try:
                        calendar = session_calendar(record.metadata.get('sessionWindows'), symbol=symbol)
                        params = normalize_no_overnight_params(rule.get('params') or {})
                        for session in calendar.sessions:
                            deadlines = (session.opened, session.closed,
                                session_cutoff(session.closed, params['noEntryBeforeCloseMinutes']),
                                session_cutoff(session.closed, params['forceCloseBeforeCloseMinutes']))
                            for at in deadlines:
                                if at <= now:
                                    continue
                                key = (record.key, symbol, at)
                                wanted.add(key)
                                if key not in self.timers:
                                    def reached(key=key):
                                        self.timers.pop(key, None)
                                        self.signals.notify('risk.strategy.deadline')
                                    self.timers[key] = asyncio.get_running_loop().call_later((at-now).total_seconds()+.001, reached)
                    except SessionPolicyError as exc:
                        LOGGER.warning('Session deadline awaits actual native calendar evidence: %s', exc.code)
        for key, timer in list(self.timers.items()):
            if key not in wanted:
                timer.cancel()
                self.timers.pop(key, None)

    async def run(self):
        try:
            await run_change_worker(self.signals, self.process,
                topics={'risk.strategy.policy', 'risk.strategy.positions', 'risk.strategy.deadline',
                    'orders.cash.native', 'orders.cash.command', 'orders.options.facts', 'runner.options.context',
                    'runner.connection'},
                registry_services={'orders', 'account', 'broker-runner', 'strategy-spec'}, logger=LOGGER)
        finally:
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            self.service._session_runtime = None
