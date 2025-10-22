from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service.application import create_app
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.resources import OptimizerServiceResources
from src.optimizer_service.plan_repository import OPTIMIZER_PLANS_SCHEMA
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA


class _NoopGenerator:
    def generate(self, request):  # pragma: no cover - not used in tests
        return request


def _create_app_with_resources(settings: OptimizerServiceSettings):
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async def setup_schema() -> None:
        async with engine.begin() as session:
            await session.execute(OPTIMIZER_JOBS_SCHEMA)
            await session.execute(
                OPTIMIZER_PLANS_SCHEMA.replace("AUTO_INCREMENT", "AUTOINCREMENT")
            )

    asyncio.run(setup_schema())

    resources = OptimizerServiceResources(
        database_factory=lambda: engine,
        generator=_NoopGenerator(),
    )

    app = create_app(settings=settings, resources=resources)
    return app, engine


def test_optimizer_ui_routes_and_static_assets() -> None:
    settings = OptimizerServiceSettings()
    app, engine = _create_app_with_resources(settings)

    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "DOM Optimizer" in index.text
        assert settings.ui_static_mount in index.text

        compare = client.get("/compare")
        assert compare.status_code == 200
        assert "参数组横评" in compare.text

        static_asset = client.get(f"{settings.ui_static_mount}/css/main.css")
        assert static_asset.status_code == 200
        assert ".opt-main" in static_asset.text

    asyncio.run(engine.dispose())


def test_optimizer_ui_can_be_disabled() -> None:
    settings = OptimizerServiceSettings(ui_enabled=False)
    app, engine = _create_app_with_resources(settings)

    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 404

        static_asset = client.get(f"{settings.ui_static_mount}/css/main.css")
        assert static_asset.status_code == 404

    asyncio.run(engine.dispose())

