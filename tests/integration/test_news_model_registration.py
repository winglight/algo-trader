from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.ai_model_ops import router as ai_router
from src.ai_model_ops.dependencies import (
    get_news_activation_bridge,
    get_news_model_catalog,
)


def _register(client: TestClient, version: str, latency: int = 200) -> None:
    response = client.post(
        "/ai-model-ops/news-models/register",
        json={
            "version": version,
            "metrics": {"accuracy": 0.9},
            "metadata": {
                "embedding_dimension": 64,
                "score_min": -1,
                "score_max": 1,
                "latency_ms": latency,
            },
        },
    )
    assert response.status_code == 201


def test_activation_event_updates_active_version() -> None:
    app = FastAPI()
    app.include_router(ai_router)
    client = TestClient(app)

    get_news_model_catalog().clear()

    _register(client, "news-alpha", latency=150)
    _register(client, "news-beta", latency=220)

    bridge = get_news_activation_bridge()
    bridge.handle_event("news_service.model.activated", {"version": "news-beta"})

    catalog = get_news_model_catalog()
    assert catalog.active_version == "news-beta"

    response = client.get("/ai-model-ops/news-models")
    assert response.status_code == 200
    payload = response.json()
    assert payload["active_version"] == "news-beta"
    assert any(model.get("active") for model in payload["models"] if model["id"] == "news-beta")
