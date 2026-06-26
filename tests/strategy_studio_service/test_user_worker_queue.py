from __future__ import annotations

import asyncio

import pytest

from src.strategy_studio_service.user_worker_queue import UserWorkerQueue
from src.strategy_studio_service.service import StrategyStudioService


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


@pytest.mark.asyncio
async def test_user_worker_queue_allows_configured_same_user_concurrency() -> None:
    queue = UserWorkerQueue()
    events: list[str] = []
    release = asyncio.Event()

    async def run(label: str) -> None:
        events.append(f"{label}:start")
        await release.wait()
        events.append(f"{label}:end")

    first_task = asyncio.create_task(
        queue.enqueue(
            user_key="tenant:admin",
            job_id="job-1",
            job_type="test",
            run=lambda: run("first"),
            max_concurrency=2,
        )
    )
    second_task = asyncio.create_task(
        queue.enqueue(
            user_key="tenant:admin",
            job_id="job-2",
            job_type="test",
            run=lambda: run("second"),
            max_concurrency=2,
        )
    )
    await _wait_until(lambda: sorted(events) == ["first:start", "second:start"])

    release.set()
    await asyncio.gather(first_task, second_task)
    assert sorted(events[:2]) == ["first:start", "second:start"]


@pytest.mark.asyncio
async def test_user_worker_queue_zero_concurrency_means_no_per_user_cap() -> None:
    queue = UserWorkerQueue()
    events: list[str] = []
    release = asyncio.Event()

    async def run(label: str) -> None:
        events.append(f"{label}:start")
        await release.wait()
        events.append(f"{label}:end")

    tasks = [
        asyncio.create_task(
            queue.enqueue(
                user_key="tenant:admin",
                job_id=f"job-{index}",
                job_type="test",
                run=lambda label=str(index): run(label),
                max_concurrency=0,
            )
        )
        for index in range(3)
    ]
    await _wait_until(lambda: len([event for event in events if event.endswith(":start")]) == 3)

    release.set()
    await asyncio.gather(*tasks)


def test_strategy_studio_service_resolves_admin_worker_concurrency() -> None:
    service = object.__new__(StrategyStudioService)
    service._user_worker_concurrency = 1
    service._admin_user_worker_concurrency = 0

    assert service._resolve_user_worker_concurrency({"__cloudIsAdmin__": "true"}) == 0
    assert service._resolve_user_worker_concurrency({"__cloudRoles__": "viewer"}) == 1
    assert service._resolve_user_worker_concurrency({"__cloudRoles__": "platform_admin"}) == 0
    assert service._resolve_user_worker_concurrency({"__cloudTenantId__": "tenant_admin", "__cloudUserId__": "user_admin"}) == 0


@pytest.mark.asyncio
async def test_worker_pool_slot_acquisition_rotates_across_workers() -> None:
    service = object.__new__(StrategyStudioService)
    service._worker_pool_container_count = 4
    service._worker_pool_container_concurrency = 8
    service._worker_pool_active_counts = {}
    service._worker_pool_lock = asyncio.Lock()
    service._worker_pool_next_index = 1

    indexes = [await service._acquire_worker_pool_slot() for _ in range(4)]

    assert indexes == [1, 2, 3, 4]
