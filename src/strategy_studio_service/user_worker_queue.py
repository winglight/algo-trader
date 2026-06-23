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
    queued_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class _UserWorkerState:
    queue: deque[UserWorkerJob] = field(default_factory=deque)
    active: bool = False
    active_job_id: str | None = None
    active_job_type: str | None = None
    active_completion: asyncio.Future[None] | None = None
    task: asyncio.Task[None] | None = None


class UserWorkerQueue:
    """Serializes long-running jobs per user while allowing cross-user parallelism."""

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
                )
            )
            if state.task is None or state.task.done():
                state.task = asyncio.create_task(
                    self._drain_user_queue(normalized_user_key),
                    name=f"studio-user-worker:{normalized_user_key}",
                )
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

    async def _drain_user_queue(self, user_key: str) -> None:
        while True:
            async with self._lock:
                state = self._states.get(user_key)
                if state is None or not state.queue:
                    if state is not None:
                        state.active = False
                        state.active_job_id = None
                        state.active_job_type = None
                        state.active_completion = None
                    return
                job = state.queue.popleft()
                state.active = True
                state.active_job_id = job.job_id
                state.active_job_type = job.job_type
                state.active_completion = job.completion
            if job.completion.cancelled():
                continue
            run_task = asyncio.create_task(job.run(), name=f"studio-user-worker-job:{job.job_id}")
            try:
                done, _ = await asyncio.wait(
                    {run_task, job.completion},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if job.completion in done and job.completion.cancelled() and not run_task.done():
                    run_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await run_task
                    continue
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
                    current = self._states.get(user_key)
                    if current is not None and current.active_job_id == job.job_id:
                        current.active_job_id = None
                        current.active_job_type = None
                        current.active_completion = None
                        current.active = False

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
                if state.active_job_id == normalized_job_id and state.active_completion is not None:
                    if not state.active_completion.done():
                        state.active_completion.cancel()
                    return True
        return False

    async def snapshot(self) -> dict[str, dict[str, object]]:
        async with self._lock:
            return {
                user_key: {
                    "active": state.active,
                    "activeJobId": state.active_job_id,
                    "activeJobType": state.active_job_type,
                    "queued": len(state.queue),
                    "queuedJobIds": [job.job_id for job in state.queue],
                    "queuedJobs": [
                        {
                            "jobId": job.job_id,
                            "jobType": job.job_type,
                            "queuedAt": job.queued_at.isoformat(),
                        }
                        for job in state.queue
                    ],
                }
                for user_key, state in self._states.items()
                if state.active or state.queue
            }

    @staticmethod
    def normalize_user_key(user_key: str | None) -> str:
        normalized = str(user_key or "").strip()
        return normalized or "local:guest"
