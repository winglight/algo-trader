"""Tests for the news sentiment service API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.news_service import router
from src.news_service.dependencies import (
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


def test_list_news_returns_items() -> None:
    app = _create_app()
    client = TestClient(app)

    repository = get_repository()
    repository.clear()
    repository.add_news_items(
        [
            {
                "id": "mock:1",
                "source": "mock-feed",
                "title": "Fed chair comments on inflation path",
                "summary": "Markets respond to dovish signals from the central bank.",
                "symbols": ["BTC-USDT", "ETH-USDT"],
                "sentiment": 0.65,
                "published_at": datetime.now(UTC) - timedelta(minutes=5),
            }
        ]
    )

    response = client.get("/news-service/news")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["items"][0]["title"].startswith("Fed chair")


def test_submit_training_job_publishes_signal() -> None:
    app = _create_app()
    client = TestClient(app)

    response = client.post(
        "/news-service/news/train_jobs",
        json={"dataset": "baseline", "notes": "weekly refresh"},
    )
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "accepted"
    assert "job_id" in data

    backend = get_signal_backend()
    events = list(backend.events)
    assert any(channel == "news_service.signals" for channel, _ in events)


def test_get_model_version_returns_metadata() -> None:
    app = _create_app()
    client = TestClient(app)

    repository = get_repository()
    repository.register_model_version("v1", description="fine-tuned", metrics={"accuracy": 0.78})

    response = client.get("/news-service/news/models/v1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["version"] == "v1"
    assert payload["metrics"]["accuracy"] == 0.78
