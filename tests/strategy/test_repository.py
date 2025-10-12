import pytest

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.registry import StrategyConfigModel, StrategyScheduleModel, TimeWindowModel
from src.strategy.repository import STRATEGIES_SCHEMA, StrategyRepository


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_strategy_repository_persistence_roundtrip(anyio_backend: str) -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with session_factory() as session:
        await session.execute(STRATEGIES_SCHEMA)

    repository = StrategyRepository(session_factory)

    schedule = StrategyScheduleModel(
        skip_weekends=False,
        windows=[TimeWindowModel(start="09:30:00", end="16:00:00")],
    )
    config = StrategyConfigModel(
        strategy_id="alpha",
        strategy_type="dom_momentum",
        title="Alpha DOM",
        description="DOM strategy",
        enabled=True,
        parameters={"pressure_threshold": 120.0, "order_quantity": 2.0},
        schedule=schedule,
    )

    record = await repository.save(config)
    assert record.strategy_id == "alpha"
    assert record.schedule is not None
    assert record.parameters["pressure_threshold"] == 120.0

    fetched = await repository.get("alpha")
    assert fetched is not None
    assert fetched.schedule is not None
    assert fetched.schedule.windows[0].start == "09:30:00"

    updated = fetched.model_copy(
        update={
            "enabled": False,
            "parameters": {"pressure_threshold": 150.0, "order_quantity": 3.0},
        }
    )
    await repository.save(updated)

    refreshed = await repository.get("alpha")
    assert refreshed is not None
    assert refreshed.enabled is False
    assert refreshed.parameters["order_quantity"] == 3.0

    records = await repository.list()
    assert len(records) == 1

    removed = await repository.delete("alpha")
    assert removed is True
    assert await repository.get("alpha") is None

    await engine.dispose()
