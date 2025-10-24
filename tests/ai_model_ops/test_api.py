"""Tests for the AI Model Ops FastAPI router."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.ai_model_ops import router
from src.ai_model_ops.dependencies import (
    get_event_publisher,
    get_news_model_catalog,
    get_model_registry,
    get_settings,
)


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


def _reset_catalog() -> None:
    get_news_model_catalog().clear()


def _reset_registry() -> None:
    get_model_registry().clear()


def test_create_training_job_accepts_request() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    start_at = datetime.now(tz=timezone.utc) - timedelta(days=30)
    end_at = datetime.now(tz=timezone.utc)

    payload = {
        "symbol": "AAPL",
        "timeframe": "1d",
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
        "features": ["ohlcv", "technical"],
    }

    response = client.post("/ai-model-ops/train_jobs", json=payload)
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "accepted"
    assert "job_id" in data

    event_publisher = get_event_publisher()
    events = list(event_publisher.events)
    assert any(channel == "ai_model_ops.result" for channel, _ in events)


def test_create_optimize_job_records_event() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    payload = {
        "base_job_id": "job-123",
        "search_space": {"algorithm": "bayesian", "parameters": {"lr": [0.1, 0.2]}}
    }

    response = client.post("/ai-model-ops/optimize_jobs", json=payload)
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "accepted"
    assert "job_id" in data

    status_response = client.get(f"/ai-model-ops/jobs/{data['job_id']}")
    assert status_response.status_code == 200
    status_payload = status_response.json()
    assert status_payload["job_type"] == "optimize"


def test_activate_model_publishes_event() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    response = client.post(
        "/ai-model-ops/models/trend-model/v1/activate",
        json={"reason": "promote best score"},
    )
    assert response.status_code == 202

    event_publisher = get_event_publisher()
    events = list(event_publisher.events)
    assert any(
        channel == "ai_model_ops.result" and payload.get("status") == "activated"
        for channel, payload in events
    )


def test_list_model_versions_returns_registered_entries() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    client.post(
        "/ai-model-ops/models/trend_probability/v1/activate",
        json={"reason": "seed"},
    )

    response = client.get("/ai-model-ops/models/trend_probability/versions")
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload.get("versions"), list)
    assert payload["versions"]
    assert payload["versions"][0]["version"] == "v1"


def _register_sample_news_model(client: TestClient) -> str:
    payload = {
        "version": "news-v1",
        "metrics": {"accuracy": 0.92},
        "artifact_path": "/tmp/news-v1",
        "metadata": {
            "embedding_dimension": 128,
            "score_min": 0,
            "score_max": 1,
            "latency_ms": 180,
        },
    }
    response = client.post("/ai-model-ops/news-models/register", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["model_id"] == "news-v1"
    assert data["active"] is True
    return payload["version"]


def test_register_and_list_news_models() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    _register_sample_news_model(client)

    list_response = client.get("/ai-model-ops/news-models")
    assert list_response.status_code == 200
    payload = list_response.json()
    assert payload["active_version"] == "news-v1"
    assert payload["models"]
    assert payload["models"][0]["id"] == "news-v1"


def test_training_job_defaults_to_active_news_model() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    _register_sample_news_model(client)

    start_at = datetime.now(tz=timezone.utc) - timedelta(days=7)
    end_at = datetime.now(tz=timezone.utc)
    response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "BTC-USDT",
            "timeframe": "4h",
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "features": ["ohlcv"],
            "fusion": {"enable_news_features": True},
        },
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    status_response = client.get(f"/ai-model-ops/jobs/{job_id}")
    assert status_response.status_code == 200
    detail = status_response.json().get("detail", {})
    fusion = detail.get("fusion", {})
    assert fusion.get("news_model_version") == "news-v1"


def test_training_job_rejects_unknown_news_model() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    start_at = datetime.now(tz=timezone.utc) - timedelta(days=7)
    end_at = datetime.now(tz=timezone.utc)
    response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "BTC-USDT",
            "timeframe": "4h",
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "features": ["ohlcv"],
            "fusion": {"enable_news_features": True, "news_model_version": "missing"},
        },
    )
    assert response.status_code == 400


def test_overview_returns_aggregated_snapshot() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()
    news_version = _register_sample_news_model(client)

    start_at = datetime.now(tz=timezone.utc) - timedelta(days=2)
    end_at = datetime.now(tz=timezone.utc) - timedelta(days=1)
    train_response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "ETH-USDT",
            "timeframe": "4h",
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "features": ["ohlcv", "news"],
            "fusion": {"enable_news_features": True},
        },
    )
    assert train_response.status_code == 202
    job_id = train_response.json()["job_id"]

    client.post(
        "/ai-model-ops/models/trend_probability/v1/activate",
        json={"reason": "dashboard test"},
    )

    publisher = get_event_publisher()
    settings = get_settings()
    publisher.publish_result(
        job_id,
        status="completed",
        job_type="training",
        result={"accuracy": 0.91, "f1": 0.88},
    )

    overview_response = client.get("/ai-model-ops/overview")
    assert overview_response.status_code == 200
    payload = overview_response.json()
    assert payload["model_name"] == settings.registry.model_name
    assert payload["fusion"]["news_model_version"] == news_version
    assert payload["fusion"]["strategy"] in {"early", "mid", "late"}
    assert payload["recent_jobs"][0]["job_id"] == job_id
    assert payload["recent_results"]
    metrics_entry = next((item for item in payload["recent_results"] if item["metrics"]), None)
    assert metrics_entry is not None
    assert abs(metrics_entry["metrics"]["accuracy"] - 0.91) < 1e-6
    assert payload["active_model"]["version"] == "v1"
    assert payload["active_model"]["news_model_version"] == news_version
