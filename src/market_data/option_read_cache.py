"""Bounded reuse of native reads, without changing their observation times."""

import asyncio
from collections import OrderedDict
from time import monotonic


class OptionReadCache:
    def __init__(self, limit=256):
        self.limit = limit
        self.values = OrderedDict()
        self.pending = {}

    async def read(self, key, load, *, ttl, valid):
        cached = self.values.get(key)
        if cached is not None:
            until, value = cached
            if monotonic() < until and valid(value):
                self.values.move_to_end(key)
                return value
            self.values.pop(key, None)

        task = self.pending.get(key)
        if task is None:
            async def fill():
                value = await load()
                if valid(value):
                    self.values[key] = (monotonic() + ttl, value)
                    self.values.move_to_end(key)
                    while len(self.values) > self.limit:
                        self.values.popitem(last=False)
                return value
            task = self.pending[key] = asyncio.create_task(fill())
            def finished(done):
                self.pending.pop(key, None)
                # A caller cancellation must not cancel a read shared by others.
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        return await asyncio.shield(task)
