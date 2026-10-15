"""Replace only Redis delivery; keep all service/domain transactions real."""
import asyncio


class MemoryChangeSignals:
    def __init__(self):
        self.events = []
        self.changed = asyncio.Event()

    def notify(self, topic, subject='*'):
        self.events.append((topic, subject))
        previous, self.changed = self.changed, asyncio.Event()
        previous.set()

    async def open(self):
        bus = self
        class Cursor:
            def __init__(self):
                self.position = len(bus.events)
            async def wait(self):
                while self.position == len(bus.events):
                    changed = bus.changed
                    if self.position == len(bus.events):
                        await changed.wait()
                hints = bus.events[self.position:self.position+100]
                self.position += len(hints)
                return hints
        return Cursor()
