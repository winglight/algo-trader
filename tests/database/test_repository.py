from __future__ import annotations

import asyncio

from src.database.engine import create_async_engine, create_session_factory
from src.database.repository import BaseRepository
from src.database.settings import DatabaseSettings, RetryPolicy


def test_execute_and_fetch():
    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)
        session_factory = create_session_factory(engine)

        async with engine.begin() as session:
            await session.execute(
                "CREATE TABLE widgets (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, value INTEGER)"
            )

        repo = BaseRepository(session_factory, retry_policy=RetryPolicy(attempts=2, base_delay=0))

        await repo.execute(
            "INSERT INTO widgets (name, value) VALUES (?, ?)",
            ("widget-a", 42),
        )
        await repo.execute(
            "INSERT INTO widgets (name, value) VALUES (?, ?)",
            ("widget-b", 100),
        )

        rows = await repo.fetch_all(
            "SELECT name, value FROM widgets ORDER BY value ASC"
        )
        assert [row["name"] for row in rows] == ["widget-a", "widget-b"]

        row = await repo.fetch_one(
            "SELECT name, value FROM widgets WHERE name = ?",
            ("widget-b",),
        )
        assert row["value"] == 100

        await engine.dispose()

    asyncio.run(scenario())


def test_retry_policy_retries_on_error():
    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)
        base_session_factory = create_session_factory(engine)

        async with engine.begin() as session:
            await session.execute(
                "CREATE TABLE widgets (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, value INTEGER)"
            )

        failure_state = {"count": 0}

        def flaky_session_factory():
            base_session = base_session_factory()

            class FlakySession:
                async def __aenter__(self):
                    self._inner = await base_session.__aenter__()
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return await base_session.__aexit__(exc_type, exc, tb)

                async def execute(self, sql, parameters):
                    if failure_state["count"] == 0:
                        failure_state["count"] += 1
                        raise RuntimeError("transient failure")
                    return await base_session.execute(sql, parameters)

                async def commit(self):
                    return await base_session.commit()

            return FlakySession()

        repo = BaseRepository(flaky_session_factory, retry_policy=RetryPolicy(attempts=3, base_delay=0))

        await repo.execute(
            "INSERT INTO widgets (name, value) VALUES (?, ?)",
            ("widget-c", 2),
        )
        assert failure_state["count"] == 1

        await engine.dispose()

    asyncio.run(scenario())
