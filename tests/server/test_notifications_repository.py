import pytest

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.server.notifications import (
    NOTIFICATIONS_SCHEMA,
    NotificationManager,
    NotificationRepository,
)


@pytest.mark.anyio("asyncio")
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_notification_repository_crud_flow(anyio_backend: str) -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        await session.execute(NOTIFICATIONS_SCHEMA)

    repository = NotificationRepository(session_factory)
    manager = NotificationManager(repository=repository, max_size=5)

    first = await manager.push("Alpha alert", level="info")
    second = await manager.push("Beta warning", level="warning")
    assert first.id is not None and first.id.isdigit()
    assert second.id is not None and second.id.isdigit()
    payload = first.to_dict()
    assert payload["id"] == first.id

    cold_start_manager = NotificationManager(repository=repository, max_size=5)
    persisted = await cold_start_manager.list()
    assert {item.id for item in persisted} == {second.id, first.id}
    assert all(item.id is not None and item.id.isdigit() for item in persisted)

    total, unread = await manager.stats()
    assert total == 2
    assert unread == 2

    acked = await manager.acknowledge(first.id)
    assert acked is not None and acked.read is True

    updated = await manager.acknowledge_many([second.id])
    assert updated == 1

    total, unread = await manager.stats()
    assert (total, unread) == (2, 0)

    removed = await manager.remove(first.id)
    assert removed is True

    await manager.clear()
    total, unread = await manager.stats()
    assert (total, unread) == (0, 0)

    await engine.dispose()
