"""Push cached subscription payloads on actual native publication changes."""
import asyncio
import json
from fastapi.encoders import jsonable_encoder


class SubscriptionPayloadEvents:
    def __init__(self):
        self.waiters = {}

    def waiting(self, identity):
        return self.waiters.setdefault(identity,asyncio.Event())

    def notify(self, identity):
        event = self.waiters.pop(identity,None)
        if event is not None:
            event.set()


async def subscription_frames(service,identity):
    while True:
        if identity not in service._subscriptions:
            yield dict(subscription_id=identity,status='closed',snapshots={})
            return
        changed = service._subscription_payload_events.waiting(identity)
        async with service._state_lock:
            snapshots = {kind:dict(values[identity]) for kind,values in (
                ('market.dom',service._latest_dom),('market.ticker',service._latest_ticker),
                ('market.price.latest',service._latest_price),('market.bar',service._latest_bar))
                if identity in values}
        yield dict(subscription_id=identity,status='active',snapshots=snapshots)
        await changed.wait()


async def encoded_subscription_frames(service,identity,*,heartbeat_seconds=15):
    source = subscription_frames(service,identity)
    pending = asyncio.create_task(anext(source))
    try:
        while True:
            done,_ = await asyncio.wait({pending},timeout=heartbeat_seconds)
            if not done:
                # Protocol liveness does not read prices, snapshots or native
                # state, and carries no market-data observation timestamp.
                yield ': keepalive\n\n'
                continue
            try:
                packet = pending.result()
            except StopAsyncIteration:
                return
            yield 'data: '+json.dumps(jsonable_encoder(packet),ensure_ascii=False,allow_nan=False)+'\n\n'
            if packet['status'] == 'closed':
                return
            pending = asyncio.create_task(anext(source))
    finally:
        pending.cancel()
        await asyncio.gather(pending,return_exceptions=True)
        await source.aclose()
