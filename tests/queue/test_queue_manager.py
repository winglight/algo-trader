from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from src.queue_manager import (
    QueueEmpty,
    QueueSettings,
    RetryPolicy,
    TaskQueue,
    QueueWorker,
)

def test_enqueue_dequeue_ack():
    async def scenario():
        queue = TaskQueue(QueueSettings(name="test"))
        message = await queue.enqueue({"value": 1})

        dequeued = await queue.dequeue()
        assert dequeued.id == message.id
        assert dequeued.attempts == 1

        await queue.ack(dequeued.id)
        assert queue.inflight() == 0

    asyncio.run(scenario())


def test_visibility_timeout_requeues():
    async def scenario():
        settings = QueueSettings(
            name="timeout",
            visibility_timeout=timedelta(milliseconds=20),
            retry_policy=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        )
        queue = TaskQueue(settings)
        await queue.enqueue({"task": "work"})

        message = await queue.dequeue()
        assert message.attempts == 1

        await asyncio.sleep(0.05)
        expired = await queue.requeue_expired()
        assert expired and expired[0].id == message.id

        retried = await queue.dequeue()
        assert retried.id == message.id
        assert retried.attempts == 2

        await queue.ack(retried.id)

    asyncio.run(scenario())


def test_dead_letter_after_max_attempts():
    async def scenario():
        settings = QueueSettings(
            name="dead-letter",
            retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
        )
        queue = TaskQueue(settings)
        await queue.enqueue({"task": "die"})

        message = await queue.dequeue()
        await queue.nack(message.id, requeue=True)

        with pytest.raises(QueueEmpty):
            await queue.dequeue(timeout=0.05)

        dead_letters = queue.dead_letters
        assert len(dead_letters) == 1
        assert dead_letters[0].id == message.id

    asyncio.run(scenario())


def test_worker_processes_messages():
    async def scenario():
        settings = QueueSettings(
            name="worker",
            retry_policy=RetryPolicy(max_attempts=5, base_delay=0.0, max_delay=0.0),
        )
        queue = TaskQueue(settings)
        processed: list[int] = []

        async def handler(message):
            processed.append(message.payload["idx"])

        worker = QueueWorker(queue, handler, concurrency=2, poll_interval=0.01)
        await worker.start()

        for i in range(5):
            await queue.enqueue({"idx": i})

        await asyncio.sleep(0.1)
        await worker.stop()

        assert sorted(processed) == list(range(5))
        assert queue.inflight() == 0

    asyncio.run(scenario())


def test_worker_retries_on_failure():
    async def scenario():
        settings = QueueSettings(
            name="retry",
            retry_policy=RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
        )
        queue = TaskQueue(settings)
        attempts: list[int] = []

        async def handler(message):
            attempts.append(message.attempts)
            if message.attempts == 1:
                raise RuntimeError("first attempt fails")

        worker = QueueWorker(queue, handler, concurrency=1, poll_interval=0.01)
        await worker.start()
        await queue.enqueue({"value": "retry"})

        await asyncio.sleep(0.1)
        await worker.stop()

        assert attempts[0] == 1
        assert max(attempts) >= 2
        assert not queue.dead_letters

    asyncio.run(scenario())
