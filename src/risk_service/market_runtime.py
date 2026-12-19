"""Risk subscription restoration from owned loss, dependencies and session opens."""
import asyncio
import logging
from datetime import datetime, timezone

from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)


class _RiskMarketSignals:
    """Discard another owner's stream loss before scheduling any Risk reads."""
    def __init__(self, runtime):
        self.runtime = runtime

    async def open(self):
        cursor = await self.runtime.signals.open()
        runtime = self.runtime

        class Cursor:
            async def wait(self):
                while True:
                    hints = await cursor.wait()
                    if any(topic == 'runtime.resync'
                           or topic in {'service.registry', 'service.ready'} and subject in {'market-data', 'broker-runner', 'account'}
                           or topic in {'runner.options.context', 'runner.connection'}
                           or topic in {'market.subscription.lost', 'risk.market.source'}
                           and subject == runtime.service._market_data_owner_id
                           for topic, subject in hints):
                        return [('risk.market.source', '*')]
        return Cursor()


class MarketSubscriptionRuntime:
    def __init__(self, service, signals, *, configured=None):
        self.service, self.signals, self.configured = service, signals, configured
        self.timers = {}
        self.changed = asyncio.Event()
        service._market_subscription_runtime = self

    def notify(self):
        if self.signals is not None:
            self.signals.notify('risk.market.source', self.service._market_data_owner_id)
        else:
            self.changed.set()

    def arm(self):
        now, wanted = datetime.now(timezone.utc), set()
        for symbol, at in self.service._market_closed_until.items():
            if at <= now:
                continue
            wanted.add(symbol)
            previous = self.timers.get(symbol)
            if previous is not None and previous[0] == at:
                continue
            if previous is not None:
                previous[1].cancel()
            def reached(symbol=symbol):
                self.timers.pop(symbol, None)
                self.notify()
            self.timers[symbol] = (at, asyncio.get_running_loop().call_later(
                (at-now).total_seconds()+.001, reached))
        for symbol, (_, timer) in list(self.timers.items()):
            if symbol not in wanted:
                timer.cancel()
                self.timers.pop(symbol, None)

    async def process(self, subjects=None):
        # A dependency recovery may expose capabilities unavailable earlier.
        # A rejection is retained until a real source allows one new attempt.
        self.service._unsupported_rule_subscriptions.clear()
        try:
            if self.configured is not None:
                await self.configured()
            await self.service.recover_market_data_subscriptions(reason='source_changed')
        finally:
            self.arm()

    async def run(self):
        try:
            if self.signals is not None:
                await run_change_worker(_RiskMarketSignals(self), self.process,
                    topics={'risk.market.source'}, logger=LOGGER)
            else:
                self.changed.set()
                while True:
                    await self.changed.wait()
                    self.changed.clear()
                    try:
                        await self.process()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        LOGGER.exception('Risk subscription awaits an actual source')
        finally:
            for _, timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            self.service._market_subscription_runtime = None
