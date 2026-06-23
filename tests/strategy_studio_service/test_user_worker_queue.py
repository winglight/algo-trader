from __future__ import annotations

import asyncio

import pytest

from src.strategy_studio_service.user_worker_queue import UserWorkerQueue


async def _wait_until(predicate, *, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_user_worker_queue_serializes_jobs_for_same_user() -> None:
    queue = UserWorkerQueue()
    events: list[str] = []
    release_first = asyncio.Event()

    async def first() -> None:
        events.append("first:start")
        await release_first.wait()
        events.append("first:end")

    async def second() -> None:
        events.append("second:start")
        events.append("second:end")

    first_task = asyncio.create_task(
        queue.enqueue(user_key="tenant:user", job_id="job-1", job_type="test", run=first)
    )
    await asyncio.sleep(0)
    second_task = asyncio.create_task(
        queue.enqueue(user_key="tenant:user", job_id="job-2", job_type="test", run=second)
    )
    await _wait_until(lambda: events == ["first:start"])

    assert events == ["first:start"]
    release_first.set()
    await asyncio.gather(first_task, second_task)
    assert events == ["first:start", "first:end", "second:start", "second:end"]


@pytest.mark.asyncio
async def test_user_worker_queue_allows_different_users_to_run_concurrently() -> None:
    queue = UserWorkerQueue()
    events: list[str] = []
    release = asyncio.Event()

    async def run(label: str) -> None:
        events.append(f"{label}:start")
        await release.wait()
        events.append(f"{label}:end")

    first_task = asyncio.create_task(
        queue.enqueue(user_key="tenant:user-a", job_id="job-a", job_type="test", run=lambda: run("a"))
    )
    second_task = asyncio.create_task(
        queue.enqueue(user_key="tenant:user-b", job_id="job-b", job_type="test", run=lambda: run("b"))
    )
    await _wait_until(lambda: sorted(events) == ["a:start", "b:start"])

    assert sorted(events) == ["a:start", "b:start"]
    release.set()
    await asyncio.gather(first_task, second_task)
