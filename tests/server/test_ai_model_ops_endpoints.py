from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Iterator, Tuple

import pytest
from fastapi.testclient import TestClient

from src.server.application import create_app
from src.server.config import AppSettings
from src.server.security import AuthenticatedUser, get_current_user
from src.server.ai_model_ops_store import JobEventStore
from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit


@pytest.fixture
def ai_model_ops_app(tmp_path) -> Iterator[Tuple[TestClient, DatasetManager, JobEventStore]]:
    settings = AppSettings()
    application = create_app(settings=settings)

    async def override_user() -> AuthenticatedUser:
        now = datetime.now(timezone.utc)
        return AuthenticatedUser(
            username="tester",
            roles=("admin",),
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )

    application.dependency_overrides[get_current_user] = override_user

    cache_dir = tmp_path / "cache"
    artifacts_dir = tmp_path / "artifacts"
    manager = DatasetManager(
        cache_path=cache_dir,
        artifact_base_path=artifacts_dir,
        default_symbol="BTC-USDT",
        default_interval="1h",
        sequence_length=64,
    )
    application.state.dataset_manager = manager

    store = JobEventStore(max_events_per_job=10)
    application.state.ai_model_ops_event_store = store

    with TestClient(application) as client:
        yield client, manager, store


def test_job_event_history_pagination(ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore]) -> None:
    client, _manager, store = ai_model_ops_app
    for index in range(5):
        store.append_event(
            "ai_model_ops.progress",
            {
                "job_id": "job-123",
                "status": f"running-{index}",
                "stage": f"stage-{index}",
                "job_type": "training",
            },
        )

    response = client.get("/ai-model-ops/jobs/job-123/events", params={"limit": 2})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 5
    assert payload["next_offset"] == 2
    assert len(payload["events"]) == 2

    response = client.get(
        "/ai-model-ops/jobs/job-123/events",
        params={"limit": 2, "offset": 2, "event_type": "progress"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 5
    assert payload["next_offset"] == 4
    assert all(entry["event_type"] == "progress" for entry in payload["events"])


def test_dataset_materialize_and_listing(ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore]) -> None:
    client, manager, _store = ai_model_ops_app
    cache_path = manager.cache_path
    cache_path.mkdir(parents=True, exist_ok=True)
    cached_split = cache_path / "train.json"
    cached_split.write_text(json.dumps([{"value": 1}]), encoding="utf-8")

    response = client.post(
        "/ai-model-ops/datasets/job-42/materialize",
        json={"split": DatasetSplit.TRAIN.value},
    )
    assert response.status_code == 201
    artifact_payload = response.json()
    assert artifact_payload["split"] == DatasetSplit.TRAIN.value

    listing = client.get("/ai-model-ops/datasets/job-42")
    assert listing.status_code == 200
    artifacts = listing.json()["artifacts"]
    assert len(artifacts) == 1
    assert artifacts[0]["split"] == DatasetSplit.TRAIN.value

    cache_listing = client.get("/ai-model-ops/datasets/cache")
    assert cache_listing.status_code == 200
    payload = cache_listing.json()
    cache_entries = payload.get("splits", [])
    assert any(entry["split"] == DatasetSplit.TRAIN.value for entry in cache_entries)
