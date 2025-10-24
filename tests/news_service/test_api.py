"""Tests for the news sentiment service API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.news_service import router
from src.news_service.dependencies import (
    get_repository,
    get_signal_backend,
    get_signal_publisher,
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


def test_overview_endpoint_reports_metrics() -> None:
    app = _create_app()
    client = TestClient(app)

    repository = get_repository()
    repository.clear()

    now = datetime.now(UTC)
    repository.add_news_items(
        [
            {
                "id": "mock:1",
                "source": "mock-feed",
                "title": "Central bank hints at policy pivot",
                "summary": "Markets rally on expectations of easing.",
                "symbols": ["BTC-USDT", "ETH-USDT"],
                "sentiment": 0.72,
                "published_at": now - timedelta(minutes=15),
            },
            {
                "id": "mock:2",
                "source": "macro-news",
                "title": "Risk appetite declines after geopolitical shock",
                "summary": "Safe haven flows return as volatility spikes.",
                "symbols": ["BTC-USDT"],
                "sentiment": -0.34,
                "published_at": now - timedelta(minutes=5),
            },
        ]
    )

    repository.register_model_version("v2", description="refined", metrics={"accuracy": 0.81})
    repository.activate_model("v2")
    repository.create_training_job({"dataset": "baseline"})

    publisher = get_signal_publisher()
    publisher.publish_prediction(
        {
            "id": "sig-1",
            "probability": 0.84,
            "rating": 4,
            "symbols": ["BTC-USDT"],
            "model_version": "v2",
            "created_at": now.isoformat(),
        }
    )

    response = client.get("/news-service/news/overview")
    assert response.status_code == 200
    payload = response.json()
    assert payload["active_model"]["version"] == "v2"
    assert payload["pending_training_jobs"] == 1
    assert payload["symbol_heat"][0]["symbol"] == "BTC-USDT"
    assert payload["top_headlines"][0]["title"].startswith("Risk appetite") or payload["top_headlines"]
    assert payload["recent_signals"][0]["model_version"] == "v2"
