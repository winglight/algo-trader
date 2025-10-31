"""Tests for the AI Model Ops FastAPI router."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.responses import StreamingResponse

from src.ai_model_ops import api, router
from src.ai_model_ops import dependencies as dependencies_module
from src.ai_model_ops.dependencies import (
    get_event_publisher,
    get_news_model_catalog,
    get_model_registry,
    get_scheduler,
    get_settings,
    get_resource_template_repository,
    get_trend_model_registry,
)


@pytest.fixture(autouse=True)
def configure_resource_template_store(monkeypatch, tmp_path):
    path = tmp_path / "resource_templates.json"
    monkeypatch.setenv("AI_MODEL_OPS_RESOURCE_TEMPLATES_PATH", str(path))
    dependencies_module._get_container.cache_clear()
    try:
        yield
    finally:
        dependencies_module._get_container.cache_clear()


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


def _reset_catalog() -> None:
    get_news_model_catalog().clear()


def _reset_registry() -> None:
    get_model_registry().clear()


def _reset_datasets() -> None:
    api._reset_dataset_state()


def _reset_templates() -> None:
    get_resource_template_repository().reset()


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
        "resource_template": "balanced",
        "synthetic_rows": 500,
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


def test_experiment_progress_and_stream() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    start_at = datetime.now(tz=timezone.utc) - timedelta(days=1)
    end_at = datetime.now(tz=timezone.utc)
    response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "SOL-USDT",
            "timeframe": "1h",
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "features": ["ohlcv"],
        },
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]

    progress_response = client.get("/ai-model-ops/experiments/progress")
    assert progress_response.status_code == 200
    experiments = progress_response.json()["experiments"]
    assert experiments
    assert any(experiment["id"] == job_id for experiment in experiments)

    settings = get_settings()
    scheduler = get_scheduler()
    publisher = get_event_publisher()

    async def _open_stream() -> StreamingResponse:
        return await api.stream_experiment_events(settings, scheduler, publisher)

    stream_response = asyncio.run(_open_stream())
    assert isinstance(stream_response, StreamingResponse)


def test_fusion_defaults_and_templates() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_templates()

    defaults_response = client.get("/ai-model-ops/fusion/defaults")
    assert defaults_response.status_code == 200
    defaults_payload = defaults_response.json()
    assert defaults_payload["defaults"]["fusionStrategy"]
    assert defaults_payload["synthetic"]["maxRows"] > 0

    templates_response = client.get("/ai-model-ops/resources/templates")
    assert templates_response.status_code == 200
    templates = templates_response.json()["templates"]
    assert any(template["id"] == "standard-gpu" for template in templates)


def test_create_resource_template_persists_entry() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_templates()

    payload = {
        "id": "cpu-heavy",
        "name": "CPU heavy",
        "description": "Optimised for CPU bound operations",
        "resources": {"cpu": 32, "memoryGb": 64}
    }

    response = client.post("/ai-model-ops/resources/templates", json=payload)
    assert response.status_code == 201
    assert response.headers["Location"].endswith("/resources/templates/cpu-heavy")

    repository = get_resource_template_repository()
    created = repository.get("cpu-heavy")
    assert created is not None
    assert created.name == "CPU heavy"
    assert created.resources.cpu == 32


def test_update_resource_template_modifies_store() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_templates()

    default_template = get_settings().default_resource_template

    response = client.put(
        f"/ai-model-ops/resources/templates/{default_template}",
        json={
            "name": "Balanced GPU",
            "resources": {"cpu": 10, "gpu": 2}
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Balanced GPU"
    assert body["resources"]["cpu"] == 10
    assert body["resources"]["gpu"] == 2

    repository = get_resource_template_repository()
    updated = repository.get(default_template)
    assert updated is not None
    assert updated.name == "Balanced GPU"
    assert updated.resources.cpu == 10
    assert updated.resources.gpu == 2


def test_delete_resource_template_removes_entry() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_templates()

    creation = client.post(
        "/ai-model-ops/resources/templates",
        json={
            "id": "transient",
            "name": "Transient",
            "resources": {"cpu": 4, "memoryGb": 16}
        },
    )
    assert creation.status_code == 201

    delete_response = client.delete("/ai-model-ops/resources/templates/transient")
    assert delete_response.status_code == 204

    listing = client.get("/ai-model-ops/resources/templates")
    assert listing.status_code == 200
    identifiers = {template["id"] for template in listing.json()["templates"]}
    assert "transient" not in identifiers


def test_delete_default_template_is_rejected() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_templates()

    default_template = get_settings().default_resource_template
    response = client.delete(f"/ai-model-ops/resources/templates/{default_template}")
    assert response.status_code == 400


def test_dataset_endpoints_manage_state() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_datasets()

    initial_response = client.get("/ai-model-ops/datasets/splits")
    assert initial_response.status_code == 200
    initial_payload = initial_response.json()
    assert isinstance(initial_payload["splits"], list)
    assert initial_payload["syntheticEnabled"] is False
    assert initial_payload["defaults"]["defaultSymbol"]
    assert initial_payload["defaults"]["defaultInterval"]
    assert initial_payload["defaults"]["sequenceLength"] > 0

    status_response = client.get("/ai-model-ops/datasets/synthetic")
    assert status_response.status_code == 200
    assert status_response.json()["syntheticEnabled"] is False

    toggle_response = client.post("/ai-model-ops/datasets/synthetic", json={"enabled": True})
    assert toggle_response.status_code == 200
    assert toggle_response.json()["syntheticEnabled"] is True

    status_response = client.get("/ai-model-ops/datasets/synthetic")
    assert status_response.status_code == 200
    assert status_response.json()["syntheticEnabled"] is True

    creation_payload = {
        "symbol": "BTC-USDT",
        "interval": "1h",
        "lookback": 128,
        "split": "train",
    }
    create_response = client.post("/ai-model-ops/datasets/splits", json=creation_payload)
    assert create_response.status_code == 201
    created_split = create_response.json()
    assert created_split["symbol"] == "BTC-USDT"
    assert created_split["interval"] == creation_payload["interval"]
    assert created_split["startAt"]
    assert created_split["endAt"]
    assert isinstance(created_split["features"], list)
    assert created_split["features"]

    listing = client.get("/ai-model-ops/datasets/splits")
    assert listing.status_code == 200
    payload = listing.json()
    assert any(split["id"] == created_split["id"] for split in payload["splits"])
    assert payload["defaults"]["defaultInterval"]
    assert payload["splits"][0]["interval"]
    assert payload["splits"][0]["features"]

    features = client.get(f"/ai-model-ops/datasets/splits/{created_split['id']}/features")
    assert features.status_code == 200
    stats_payload = features.json()
    assert stats_payload["statistics"]


def test_structured_metrics_and_overview_endpoints() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "ADA-USDT",
            "timeframe": "1h",
            "start_at": (datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat(),
            "end_at": datetime.now(tz=timezone.utc).isoformat(),
            "features": ["ohlcv"],
        },
    )
    job_id = response.json()["job_id"]

    publisher = get_event_publisher()
    publisher.publish_result(
        job_id,
        status="succeeded",
        job_type="training",
        result={
            "duration_seconds": 120.0,
            "artifacts": [
                {"name": "model", "path": "/tmp/model.pt", "size": 1024},
            ],
        },
    )

    metrics_response = client.get("/ai-model-ops/metrics/structured")
    assert metrics_response.status_code == 200
    metrics_payload = metrics_response.json()
    assert metrics_payload["durations"]
    assert metrics_payload["artifacts"]


def test_jobs_and_registry_overview_endpoints() -> None:
    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    creation = client.post(
        "/ai-model-ops/models/trend_probability/v2/activate",
        json={"reason": "seed"},
    )
    assert creation.status_code == 202

    job_response = client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "XRP-USDT",
            "timeframe": "2h",
            "start_at": (datetime.now(tz=timezone.utc) - timedelta(days=1)).isoformat(),
            "end_at": datetime.now(tz=timezone.utc).isoformat(),
            "features": ["ohlcv"],
        },
    )
    assert job_response.status_code == 202

    jobs_summary = client.get("/ai-model-ops/jobs")
    assert jobs_summary.status_code == 200
    jobs_payload = jobs_summary.json()
    assert jobs_payload["jobs"]

    registry_response = client.get("/ai-model-ops/registry")
    assert registry_response.status_code == 200
    registry_payload = registry_response.json()
    assert registry_payload["registry"]


def test_model_catalog_endpoint_combines_configuration_and_registry(monkeypatch, tmp_path):
    catalog_definition = [
        {
            "key": "trend_probability",
            "display_name": "Trend Probability",
            "family": "timeseries",
            "granularity": "1h",
            "default_converter": "RawForwardFill",
            "supported": True,
            "capabilities": [
                {"key": "timeseries", "label": "Time-series"},
                "explainable",
            ],
            "compatibility": {
                "timeframes": ["1h"],
                "min_sequence_length": 256,
                "feature_modes": ["tabular"],
                "label_types": ["classification"],
                "supported_converters": ["RawForwardFill"],
            },
        },
        {
            "key": "deeplob",
            "display_name": "DeepLOB",
            "family": "high-frequency",
            "granularity": "1m",
            "default_converter": "LOBAssembler",
            "supported": False,
            "compatibility": {
                "timeframes": ["1m"],
                "min_sequence_length": 120,
                "feature_modes": ["lob"],
                "label_types": ["classification"],
                "supported_converters": ["LOBAssembler"],
            },
        },
    ]

    monkeypatch.setenv("AI_MODEL_OPS_MODEL_CATALOG", json.dumps(catalog_definition))
    monkeypatch.setenv("AI_MODEL_OPS_ARTIFACT_BASE_PATH", str(tmp_path / "artifacts"))
    dependencies_module._get_container.cache_clear()

    app = _create_app()
    client = TestClient(app)

    _reset_catalog()
    _reset_registry()

    registry = get_trend_model_registry()
    completed_at = datetime.now(tz=timezone.utc).isoformat()
    registry.register_model(
        model_name="trend_probability",
        job_id="job-cat-001",
        metrics={"accuracy": 0.91},
        metadata={
            "completed_at": completed_at,
            "status": "succeeded",
            "dataset_id": "btc-1h",
            "preferred_converter": "RawForwardFill",
            "artifact_path": "/tmp/model.pt",
        },
    )

    response = client.get("/ai-model-ops/model_catalog")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    entries = {entry["key"]: entry for entry in payload["models"]}
    assert "trend_probability" in entries
    trend_entry = entries["trend_probability"]
    assert trend_entry["display_name"] == "Trend Probability"
    assert trend_entry["granularity"] == "1h"
    assert trend_entry["status"] == "production"
    assert trend_entry["compatibility"]["timeframes"] == ["1h"]
    assert trend_entry["latest_training"]["version"].endswith("-v1")
    assert trend_entry["latest_training"]["metrics"]["accuracy"] == pytest.approx(0.91)
    assert trend_entry["latest_training"]["dataset_id"] == "btc-1h"
    assert trend_entry["latest_training"]["preferred_converter"] == "RawForwardFill"
    assert entries["deeplob"]["supported"] is False
    assert entries["deeplob"]["latest_training"] is None

    supported_response = client.get(
        "/ai-model-ops/model_catalog", params={"supported": "true"}
    )
    assert supported_response.status_code == 200
    supported_payload = supported_response.json()
    assert supported_payload["total"] == 1
    assert supported_payload["models"][0]["key"] == "trend_probability"
