from __future__ import annotations

from fastapi.testclient import TestClient

from src.optimizer_service.application import create_app
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.resources import OptimizerServiceResources


class _InMemoryRepository:
    async def list_jobs(self):  # pragma: no cover - simple container
        return []

    async def create(self, record):
        return record

    async def update(self, record):
        return record


class _NoopGenerator:
    def generate(self, request):  # pragma: no cover - not used in tests
        return request


def _build_resources() -> OptimizerServiceResources:
    return OptimizerServiceResources(
        repository=_InMemoryRepository(),
        generator=_NoopGenerator(),
    )


def test_optimizer_ui_routes_and_static_assets() -> None:
    settings = OptimizerServiceSettings()
    app = create_app(settings=settings, resources=_build_resources())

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


def test_optimizer_ui_can_be_disabled() -> None:
    settings = OptimizerServiceSettings(ui_enabled=False)
    app = create_app(settings=settings, resources=_build_resources())

    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 404

        static_asset = client.get(f"{settings.ui_static_mount}/css/main.css")
        assert static_asset.status_code == 404

