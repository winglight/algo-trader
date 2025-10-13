import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.resources import StrategyServiceResources
from src.strategy.repository import STRATEGIES_SCHEMA, StrategyRepository
from src.strategy.routes import include_routes


def test_strategy_routes_persist_configuration() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async def _prepare() -> None:
        async with session_factory() as session:
            await session.execute(STRATEGIES_SCHEMA)

    asyncio.run(_prepare())

    repository = StrategyRepository(session_factory)
    resources = StrategyServiceResources(repository=repository)
    resources.initialise()
    runner = resources.create_runner()

    app = FastAPI()
    include_routes(app)

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_repository = repository

    client = TestClient(app)
    strategy_id = "strat-persist"

    create_payload = {
        "strategy_id": strategy_id,
        "strategy_type": "dom_momentum",
        "title": "DOM Persisted",
        "symbol": "MNQ",
        "instrument": "MNQ",
        "enabled": True,
        "parameters": {"pressure_threshold": 120.0, "order_quantity": 2.0},
    }

    with client:
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201

        stored = asyncio.run(repository.get(strategy_id))
        assert stored is not None
        assert stored.parameters["pressure_threshold"] == 120.0
        assert stored.parameters["symbol"] == "MNQ"

        update_payload = {
            **create_payload,
            "symbol": "ES",
            "instrument": "ES",
            "parameters": {"pressure_threshold": 150.0, "order_quantity": 3.0},
        }

        updated = client.put(f"/strategies/{strategy_id}", json=update_payload)
        assert updated.status_code == 200

        stored_after_full_update = asyncio.run(repository.get(strategy_id))
        assert stored_after_full_update is not None
        assert stored_after_full_update.parameters["pressure_threshold"] == 150.0
        assert stored_after_full_update.parameters["symbol"] == "ES"

        update = client.post(
            f"/strategies/{strategy_id}/parameters",
            json={"parameters": {"order_quantity": 5.0}},
        )
        assert update.status_code == 200

        stored_after_update = asyncio.run(repository.get(strategy_id))
        assert stored_after_update is not None
        assert stored_after_update.parameters["order_quantity"] == 5.0

        schedule_payload = {
            "skip_weekends": False,
            "windows": [{"start": "09:00:00", "end": "10:00:00"}],
        }
        schedule = client.post(
            f"/strategies/{strategy_id}/schedule",
            json=schedule_payload,
        )
        assert schedule.status_code == 200

        stored_after_schedule = asyncio.run(repository.get(strategy_id))
        assert stored_after_schedule is not None
        assert stored_after_schedule.schedule is not None
        assert stored_after_schedule.schedule.skip_weekends is False
        assert stored_after_schedule.schedule.windows[0].start == "09:00:00"

        delete = client.delete(f"/strategies/{strategy_id}")
        assert delete.status_code == 200
        assert asyncio.run(repository.get(strategy_id)) is None

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
    asyncio.run(engine.dispose())
