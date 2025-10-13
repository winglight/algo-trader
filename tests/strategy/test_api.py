import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy.resources import StrategyServiceResources
from src.strategy.routes import include_routes
from src.strategy_service.config import StrategyServiceSettings

class _StubPubSub:
    async def listen(self, channel: str):
        async def _generator():
            try:
                while True:
                    await asyncio.sleep(3600)
                    if False:  # pragma: no cover - generator placeholder
                        yield {}
            except asyncio.CancelledError:
                raise
        return _generator()


def _create_app() -> tuple[TestClient, StrategyServiceResources, FastAPI]:
    settings = StrategyServiceSettings()
    resources = StrategyServiceResources()
    resources.initialise(settings)
    resources.set_market_data_dependencies(pubsub=_StubPubSub())
    app = FastAPI()
    include_routes(app)

    runner = resources.create_runner()

    app.state.strategy_manager = resources.manager
    app.state.strategy_registry = resources.registry
    app.state.strategy_runner = runner
    app.state.strategy_performance = resources.performance_service
    app.state.strategy_metrics_scheduler = resources.metrics_scheduler
    app.state.strategy_settings = settings
    app.state.strategy_resources = resources

    client = TestClient(app)
    return client, resources, app


def test_strategy_routes_crud_flow():
    client, resources, app = _create_app()
    runner = app.state.strategy_runner

    with client:
        templates = client.get("/strategies/templates")
        assert templates.status_code == 200
        template_ids = [item["identifier"] for item in templates.json()["templates"]]
        assert "dom_momentum" in template_ids
        assert "test_dom_1" in template_ids

        files_response = client.get("/strategies/files")
        assert files_response.status_code == 200
        files_payload = files_response.json()
        assert "files" in files_payload
        assert isinstance(files_payload["files"], list)

        create_payload = {
            "strategy_id": "strat1",
            "strategy_type": "test_dom_1",
            "title": "DOM Strategy",
            "enabled": True,
            "parameters": {"trend_threshold": 0.8},
            "auto_start": True,
            "ignore_schedule": True,
        }
        created = client.post("/strategies", json=create_payload)
        assert created.status_code == 201
        strategy = created.json()["strategy"]
        assert strategy["name"] == "strat1"

        update = client.post(
            "/strategies/strat1/parameters",
            json={"parameters": {"cooldown_seconds": 30.0}},
        )
        assert update.status_code == 200
        assert update.json()["parameters"]["cooldown_seconds"] == 30.0

        perf = client.get("/strategies/strat1/performance")
        assert perf.status_code == 200
        assert "summary" in perf.json()

        delete = client.delete("/strategies/strat1")
        assert delete.status_code == 200

    asyncio.run(runner.shutdown())
    asyncio.run(resources.metrics_scheduler.shutdown())
