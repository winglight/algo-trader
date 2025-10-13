import json
from datetime import datetime, timezone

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


def test_row_to_record_handles_sqlalchemy_style_rows() -> None:
    class FakeRow:
        def __init__(self, mapping: dict[str, object]):
            self._mapping = mapping

        def keys(self) -> list[str]:
            return list(self._mapping.keys())

        def __getitem__(self, key: str) -> object:
            return self._mapping[key]

    schedule_payload = {
        "skip_weekends": False,
        "windows": [{"start": "09:00:00", "end": "10:00:00"}],
    }
    fake_row = FakeRow(
        {
            "strategy_id": "gamma",
            "strategy_type": "dom_momentum",
            "title": "Gamma",
            "description": None,
            "enabled": 1,
            "parameters": json.dumps({"threshold": 1}),
            "schedule": json.dumps(schedule_payload),
            "created_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
            "updated_at": datetime(2024, 1, 2, tzinfo=timezone.utc),
        }
    )

    record = StrategyRepository._row_to_record(fake_row)

    assert record.strategy_id == "gamma"
    assert record.enabled is True
    assert record.schedule is not None
    assert record.schedule.windows[0].start == "09:00:00"
