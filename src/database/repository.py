from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence

from .engine import AsyncCursorResult, AsyncSession
from .settings import RetryPolicy

SessionFactory = Callable[[], AsyncSession]


class BaseRepository:
    """Provide convenience helpers for database access with retry support."""

    def __init__(
        self,
        session_factory: SessionFactory,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._retry_policy = retry_policy or RetryPolicy()

    @property
    def session_factory(self) -> SessionFactory:
        return self._session_factory

    async def execute(
        self,
        sql: str,
        parameters: Sequence | None = None,
        *,
        commit: bool = True,
    ) -> AsyncCursorResult:
        return await self._run(sql, parameters, commit=commit)

    async def fetch_all(self, sql: str, parameters: Sequence | None = None) -> list:
        result = await self._run(sql, parameters, commit=False)
        return result.fetchall()

    async def fetch_one(self, sql: str, parameters: Sequence | None = None):
        result = await self._run(sql, parameters, commit=False)
        return result.fetchone()

    async def _run(
        self,
        sql: str,
        parameters: Sequence | None,
        *,
        commit: bool,
    ) -> AsyncCursorResult:
        delays = self._retry_policy.delays() or [0.0]
        attempt = 0
        while True:
            try:
                async with self._session_factory() as session:
                    result = await session.execute(sql, tuple(parameters or ()))
                    if commit:
                        await session.commit()
                    return result
            except Exception:  # noqa: BLE001
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)


__all__ = ["BaseRepository"]
