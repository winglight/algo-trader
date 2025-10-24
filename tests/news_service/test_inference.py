from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.news_service import router
from src.news_service.dependencies import (
    get_prediction_cache,
    get_repository,
    get_signal_backend,
    reset_container_for_tests,
)


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


def setup_function() -> None:  # type: ignore[override]
    reset_container_for_tests()


def test_predict_endpoint_returns_signals_and_events() -> None:
    app = _create_app()
    client = TestClient(app)

    response = client.post(
        "/news-service/news/predict",
        json={
            "items": [
                {
                    "id": "item-1",
                    "text": "Bitcoin rallies after bullish signals",
                    "symbols": ["BTC-USDT"],
                }
            ]
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["model_version"] == "v0"
    assert len(payload["signals"]) == 1
    assert 1 <= payload["signals"][0]["rating"] <= 5

    backend = get_signal_backend()
    assert any(event[1].get("type") == "prediction" for event in backend.events)


def test_recent_signals_endpoint_uses_cache_limit() -> None:
    app = _create_app()
    client = TestClient(app)

    client.post(
        "/news-service/news/predict",
        json={
            "items": [
                {"id": f"item-{index}", "text": f"sample text {index}"}
                for index in range(3)
            ]
        },
    )

    response = client.get("/news-service/news/signals", params={"limit": 2})
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["signals"]) == 2


def test_activate_model_clears_cache_and_publishes_event() -> None:
    app = _create_app()
    client = TestClient(app)

    repository = get_repository()
    repository.register_model_version("v1", description="candidate", metrics={"accuracy": 0.9})

    client.post(
        "/news-service/news/predict",
        json={
            "items": [
                {"id": "item-1", "text": "Markets consolidate"},
            ]
        },
    )

    response = client.post("/news-service/news/models/v1/activate")
    assert response.status_code == 200
    payload = response.json()
    assert payload["version"] == "v1"
    assert repository.get_active_model().version == "v1"

    cache = get_prediction_cache()
    assert cache.recent(10) == []

    backend = get_signal_backend()
    assert any(channel == "news_service.model.activated" for channel, _ in backend.events)
