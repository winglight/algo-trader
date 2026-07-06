"""Per-user worker queue for Strategy Studio long-running jobs."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Awaitable, Callable


WorkerJobCallable = Callable[[], Awaitable[None]]


@dataclass
class UserWorkerJob:
    user_key: str
    job_id: str
    job_type: str
    run: WorkerJobCallable
    completion: asyncio.Future[None]
    max_concurrency: int
    priority: int = 0
    queued_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class _UserWorkerState:
    queue: deque[UserWorkerJob] = field(default_factory=deque)
    active_jobs: dict[str, UserWorkerJob] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)


class UserWorkerQueue:
    """Applies per-user concurrency limits while allowing cross-user parallelism."""

    def __init__(self) -> None:
        self._states: dict[str, _UserWorkerState] = {}
        self._lock = asyncio.Lock()

    async def enqueue(
        self,
        *,
        user_key: str | None,
        job_id: str,
        job_type: str,
        run: WorkerJobCallable,
        max_concurrency: int = 1,
        priority: int = 0,
    ) -> None:
        completion = asyncio.get_running_loop().create_future()
        normalized_user_key = self.normalize_user_key(user_key)
        async with self._lock:
            state = self._states.setdefault(normalized_user_key, _UserWorkerState())
            state.queue.append(
                UserWorkerJob(
                    user_key=normalized_user_key,
                    job_id=job_id,
                    job_type=job_type,
                    run=run,
                    completion=completion,
                    max_concurrency=max(0, int(max_concurrency or 0)),
                    priority=int(priority or 0),
                )
            )
            state.queue = deque(sorted(state.queue, key=lambda job: (-job.priority, job.queued_at)))
            self._schedule_locked(normalized_user_key, state)
        try:
            await completion
        except asyncio.CancelledError:
            completion.cancel()
            await self._remove_queued_job(normalized_user_key, job_id, completion)
            raise

    async def _remove_queued_job(
        self,
        user_key: str,
        job_id: str,
        completion: asyncio.Future[None],
    ) -> None:
        async with self._lock:
            state = self._states.get(user_key)
            if state is None or not state.queue:
                return
            state.queue = deque(
                job for job in state.queue if not (job.job_id == job_id and job.completion is completion)
            )

    def _schedule_locked(self, user_key: str, state: _UserWorkerState) -> None:
        while True:
            if not state.queue:
                return
            next_job = state.queue[0]
            if next_job.max_concurrency > 0 and len(state.active_jobs) >= next_job.max_concurrency:
                return
            job = state.queue.popleft()
            if job.completion.cancelled():
                continue
            state.active_jobs[job.job_id] = job
            state.tasks[job.job_id] = asyncio.create_task(
                self._run_job(user_key, job),
                name=f"studio-user-worker-job:{job.job_id}",
            )

    async def _run_job(self, user_key: str, job: UserWorkerJob) -> None:
        run_task = asyncio.create_task(job.run(), name=f"studio-user-worker-run:{job.job_id}")
        try:
            done, _ = await asyncio.wait(
                {run_task, job.completion},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if job.completion in done and job.completion.cancelled() and not run_task.done():
                run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run_task
                return
            await run_task
        except asyncio.CancelledError as exc:
            if not run_task.done():
                run_task.cancel()
            if not job.completion.done():
                job.completion.set_exception(exc)
            raise
        except Exception as exc:
            if not job.completion.done():
                job.completion.set_exception(exc)
        finally:
            if not job.completion.done():
                job.completion.set_result(None)
            async with self._lock:
                state = self._states.get(user_key)
                if state is not None:
                    state.active_jobs.pop(job.job_id, None)
                    state.tasks.pop(job.job_id, None)
                    self._schedule_locked(user_key, state)

    async def cancel_job(self, job_id: str) -> bool:
        normalized_job_id = str(job_id or "").strip()
        if not normalized_job_id:
            return False
        async with self._lock:
            for state in self._states.values():
                for job in list(state.queue):
                    if job.job_id == normalized_job_id:
                        state.queue = deque(item for item in state.queue if item.job_id != normalized_job_id)
                        if not job.completion.done():
                            job.completion.cancel()
                        return True
                active_job = state.active_jobs.get(normalized_job_id)
                if active_job is not None:
                    if not active_job.completion.done():
                        active_job.completion.cancel()
                    return True
        return False

    async def snapshot(self) -> dict[str, dict[str, object]]:
        async with self._lock:
            return {
                user_key: {
                    "active": bool(state.active_jobs),
                    "activeCount": len(state.active_jobs),
                    "activeJobId": next(iter(state.active_jobs), None),
                    "activeJobType": next((job.job_type for job in state.active_jobs.values()), None),
                    "activeJobIds": list(state.active_jobs),
                    "activeJobs": [
                        {
                            "jobId": job.job_id,
                            "jobType": job.job_type,
                            "queuedAt": job.queued_at.isoformat(),
                            "maxConcurrency": job.max_concurrency,
                            "priority": job.priority,
                        }
                        for job in state.active_jobs.values()
                    ],
                    "queued": len(state.queue),
                    "queuedJobIds": [job.job_id for job in state.queue],
                    "queuedJobs": [
                        {
                            "jobId": job.job_id,
                            "jobType": job.job_type,
                            "queuedAt": job.queued_at.isoformat(),
                            "priority": job.priority,
                        }
                        for job in state.queue
                    ],
                }
                for user_key, state in self._states.items()
                if state.active_jobs or state.queue
            }

    @staticmethod
    def normalize_user_key(user_key: str | None) -> str:
        normalized = str(user_key or "").strip()
        return normalized or "local:guest"
