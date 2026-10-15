"""One recovery command per actual price/source expiry, never an idle scan."""
import asyncio
from datetime import datetime, timedelta, timezone


class AccountPriceDeadlines:
    def __init__(self, service):
        self.service = service
        self.sources, self.timers = {}, {}
        self.pending, self.changed = {}, asyncio.Event()

    def key(self, snapshot):
        return (snapshot.symbol, snapshot.account, snapshot.contract_id, snapshot.local_symbol)

    def schedule(self, key, symbol, at):
        previous = self.timers.get(key)
        if previous is not None and previous[0] == at:
            return
        if previous is not None:
            previous[1].cancel()
        def reached():
            self.timers.pop(key, None)
            self.pending[key] = symbol
            self.changed.set()
        self.timers[key] = (at, asyncio.get_running_loop().call_later(
            max(0, (at-datetime.now(timezone.utc)).total_seconds())+.001, reached))

    def positions(self, snapshots):
        desired = set()
        for symbol, values in snapshots.items():
            for snapshot in values:
                key = self.key(snapshot)
                desired.add(key)
                if key not in self.sources:
                    self.sources[key] = None
                    self.schedule(key, symbol, datetime.now(timezone.utc)+self.timeout())
        for key in list(self.sources):
            if key not in desired:
                self.sources.pop(key, None)
                self.pending.pop(key, None)
                timer = self.timers.pop(key, None)
                if timer is not None:
                    timer[1].cancel()
        symbols = set(snapshots)
        for key, (_, timer) in list(self.timers.items()):
            if key[0] == 'market_open' and key[1] not in symbols:
                timer.cancel()
                self.timers.pop(key, None)

    def timeout(self):
        return timedelta(seconds=max(.1, float(self.service._settings.market_data_stale_after_seconds)))

    def pushed(self, snapshot, symbol, at):
        key = self.key(snapshot)
        if key not in self.sources or self.sources[key] is not None and at <= self.sources[key]:
            return
        self.sources[key] = at
        self.pending.pop(key, None)
        self.schedule(key, symbol, at+self.timeout())

    def is_expired(self, symbol):
        now = datetime.now(timezone.utc)
        return any(key[0].strip().upper() == symbol and
            (key not in self.timers or self.timers[key][0] <= now) for key in self.sources)

    def has_symbol(self, symbol):
        return any(key[0].strip().upper() == symbol for key in self.sources)

    def market_open(self, symbol, at):
        key = ('market_open', symbol)
        if at is not None and at > datetime.now(timezone.utc):
            self.schedule(key, symbol, at)

    async def wait(self):
        await self.changed.wait()
        values = set(self.pending.values())
        self.pending = {}
        self.changed.clear()
        return values

    def request(self, symbols):
        for symbol in symbols:
            self.pending[('source',symbol)] = symbol
        if symbols:
            self.changed.set()

    def close(self):
        for _, timer in self.timers.values():
            timer.cancel()
        self.timers.clear()
        self.sources.clear()
        self.pending.clear()
        self.changed.clear()
