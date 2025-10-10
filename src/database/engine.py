from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .settings import DatabaseSettings


@dataclass(slots=True)
class AsyncCursorResult:
    """Wrapper around sqlite3 cursor for async workflows."""

    _cursor: sqlite3.Cursor

    def fetchall(self) -> list[sqlite3.Row]:
        return self._cursor.fetchall()

    def fetchone(self) -> sqlite3.Row | None:
        return self._cursor.fetchone()

    def rowcount(self) -> int:
        return self._cursor.rowcount


class AsyncSession:
    def __init__(self, engine: "AsyncEngine") -> None:
        self._engine = engine
        self._connection = engine.connection
        self._lock = engine._lock

    async def __aenter__(self) -> "AsyncSession":
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            await asyncio.to_thread(self._connection.commit)
        else:
            await asyncio.to_thread(self._connection.rollback)
        self._lock.release()

    async def execute(self, sql: str, parameters: tuple | list | None = None) -> AsyncCursorResult:
        params = parameters or ()
        cursor = await asyncio.to_thread(self._connection.execute, sql, params)
        return AsyncCursorResult(cursor)

    async def commit(self) -> None:
        await asyncio.to_thread(self._connection.commit)

    async def rollback(self) -> None:
        await asyncio.to_thread(self._connection.rollback)


class AsyncEngine:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def begin(self) -> AsyncSession:
        session = AsyncSession(self)
        try:
            await session.__aenter__()
            yield session
            await session.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001
            await session.__aexit__(type(exc), exc, exc.__traceback__)
            raise

    def session_factory(self) -> Callable[[], AsyncSession]:
        return lambda: AsyncSession(self)

    async def dispose(self) -> None:
        await asyncio.to_thread(self.connection.close)


def _create_sqlite_connection(dsn: str) -> sqlite3.Connection:
    if dsn in {"sqlite:///:memory:", "sqlite+memory://"}:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
    elif dsn.startswith("sqlite:///"):
        path = dsn.removeprefix("sqlite:///") or ":memory:"
        conn = sqlite3.connect(path, check_same_thread=False)
    else:
        raise ValueError(f"Unsupported DSN for builtin engine: {dsn}")
    conn.row_factory = sqlite3.Row
    return conn


def create_async_engine(settings: DatabaseSettings) -> AsyncEngine:
    """Create a lightweight async engine for SQLite-backed tests."""

    connection = _create_sqlite_connection(settings.dsn)
    return AsyncEngine(connection)


def create_session_factory(engine: AsyncEngine):
    """Expose a callable producing ``AsyncSession`` instances."""

    return engine.session_factory()


__all__ = [
    "AsyncCursorResult",
    "AsyncEngine",
    "AsyncSession",
    "create_async_engine",
    "create_session_factory",
]
