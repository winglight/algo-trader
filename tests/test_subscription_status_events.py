import asyncio

import pytest

from src.server.subscription_status_events import SubscriptionStatusRelay


class Hub:
    active = True
    def __init__(self):
        self.rows = []
    def has_subscribers(self, _topic):
        return self.active
    async def broadcast(self, _topic, payload):
        self.rows.append(payload)


@pytest.mark.asyncio
async def test_join_captures_once_idle_does_not_read_and_later_join_replays():
    hub, reads = Hub(), []
    async def load():
        reads.append(1)
        return [{'deploymentId': 7, 'runtimeLogGroups': {'state': 'ready'}, 'publishedAt': 'original'}]
    relay = SubscriptionStatusRelay(load, hub)
    await relay.subscription_changed()
    await relay._task
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(reads) == 1
    assert hub.rows[0]['publishedAt'] == 'original'
    await relay.subscription_changed()
    await relay._task
    assert len(reads) == len(hub.rows) == 2
    await relay.close()


@pytest.mark.asyncio
async def test_runtime_event_wins_over_inflight_older_snapshot():
    hub, entered, release = Hub(), asyncio.Event(), asyncio.Event()
    async def load():
        entered.set()
        await release.wait()
        return [{'deploymentId': 7, 'runtimeLogGroups': {'state': 'old'}}]
    relay = SubscriptionStatusRelay(load, hub)
    await relay.subscription_changed()
    await entered.wait()
    await relay.publish({'deploymentId': 7, 'runtimeLogGroups': {'state': 'new'}, 'publishedAt': 'native'})
    release.set()
    await relay._task
    assert len(hub.rows) == 1
    assert hub.rows[0]['publishedAt'] == 'native'
    await relay.publish({**hub.rows[0], 'publishedAt': 'later'})
    assert len(hub.rows) == 1
    await relay.close()


@pytest.mark.asyncio
async def test_business_failure_waits_for_next_actual_join():
    hub, reads = Hub(), []
    async def load():
        reads.append(1)
        raise ValueError('unavailable deployment')
    relay = SubscriptionStatusRelay(load, hub)
    await relay.subscription_changed()
    await relay._task
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(reads) == 1
    await relay.subscription_changed()
    await relay._task
    assert len(reads) == 2
    await relay.close()


@pytest.mark.asyncio
async def test_last_unsubscribe_cancels_inflight_capture():
    hub, entered = Hub(), asyncio.Event()
    async def load():
        entered.set()
        await asyncio.Event().wait()
    relay = SubscriptionStatusRelay(load, hub)
    await relay.subscription_changed()
    await entered.wait()
    task = relay._task
    hub.active = False
    await relay.subscription_changed()
    assert task.cancelled()
    assert not hub.rows
