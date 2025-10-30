from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from src.server.application import create_app
from src.server.config import AppSettings
from src.server.security import AuthenticatedUser, get_current_user
from src.server.ai_model_ops_store import JobEventStore
from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit

try:  # pragma: no cover - optional dependency guard mirrors production code
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover - handled in runtime environments without pyarrow
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]


@pytest.fixture
def ai_model_ops_app(tmp_path) -> Iterator[Tuple[TestClient, DatasetManager, JobEventStore, Path]]:
    market_data_dir = tmp_path / "market-data"
    settings = AppSettings(market_data_path=str(market_data_dir))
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
        yield client, manager, store, market_data_dir


class StubModelOpsClient:
    def __init__(
        self,
        jobs_payload: Any,
        registry_payload: Any,
        *,
        synthetic_enabled: bool = False,
        fusion_defaults_payload: Any | None = None,
        resource_templates_payload: Any | None = None,
        experiment_progress_payload: Any | None = None,
        experiment_event_chunks: Sequence[bytes | str] | None = None,
    ) -> None:
        self.jobs_payload = jobs_payload
        self.registry_payload = registry_payload
        self.jobs_calls = 0
        self.registry_calls = 0
        self.synthetic_enabled = synthetic_enabled
        self.toggle_calls: list[bool] = []
        self.synthetic_status_calls = 0
        self.fusion_defaults_payload = (
            fusion_defaults_payload if fusion_defaults_payload is not None else {}
        )
        self.fusion_defaults_calls = 0
        self.resource_templates_payload = (
            resource_templates_payload if resource_templates_payload is not None else {}
        )
        self.resource_templates_calls = 0
        self.experiment_progress_payload = (
            experiment_progress_payload if experiment_progress_payload is not None else {}
        )
        self.experiment_progress_calls = 0
        self.experiment_event_chunks = list(experiment_event_chunks or [])
        self.experiment_event_stream_calls = 0

    async def list_jobs(self) -> Any:
        self.jobs_calls += 1
        return self.jobs_payload

    async def list_registry(self) -> Any:
        self.registry_calls += 1
        return self.registry_payload

    async def get_synthetic_dataset_enabled(self) -> bool:
        self.synthetic_status_calls += 1
        return self.synthetic_enabled

    async def toggle_synthetic_dataset(self, enabled: bool) -> bool:
        self.synthetic_enabled = bool(enabled)
        self.toggle_calls.append(self.synthetic_enabled)
        return self.synthetic_enabled

    async def get_fusion_defaults(self) -> Any:
        self.fusion_defaults_calls += 1
        return self.fusion_defaults_payload

    async def list_resource_templates(self) -> Any:
        self.resource_templates_calls += 1
        return self.resource_templates_payload

    async def list_experiment_progress(self) -> Any:
        self.experiment_progress_calls += 1
        return self.experiment_progress_payload

    async def stream_experiment_events(self):
        self.experiment_event_stream_calls += 1

        async def iterator():
            for chunk in self.experiment_event_chunks:
                yield chunk.encode() if isinstance(chunk, str) else chunk

        return iterator()

    async def aclose(self) -> None:  # pragma: no cover - simple stub cleanup
        return None


def test_list_jobs_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    payload = {"jobs": [{"job_id": "job-1", "status": "running"}]}
    stub = StubModelOpsClient(jobs_payload=payload, registry_payload={})
    client.app.state.ai_model_ops_client = stub

    response = client.get("/ai-model-ops/jobs")
    assert response.status_code == 200
    assert response.json() == payload
    assert stub.jobs_calls == 1

    compat_response = client.get("/api/ai-model-ops/jobs")
    assert compat_response.status_code == 200
    assert compat_response.json() == payload
    assert stub.jobs_calls == 2


def test_list_experiment_progress_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    payload = {
        "experiments": [
                {
                    "experimentId": "exp-1",
                    "jobId": "job-1",
                    "status": "running",
                    "createdAt": "2024-01-01T00:00:00Z",
                    "updatedAt": "2024-01-01T01:00:00Z",
                    "stages": [
                        {
                            "stage": "training",
                            "status": "running",
                            "startedAt": "2024-01-01T00:00:00Z",
                            "completedAt": None,
                            "message": None,
                            "metrics": [
                                {
                                    "name": "accuracy",
                                    "value": 0.95,
                                    "formattedValue": "95%",
                                    "timestamp": None,
                                }
                            ],
                        }
                    ],
                    "metadata": {"tag": "alpha"},
                }
            ],
        "nextCursor": "cursor-1",
    }
    stub = StubModelOpsClient(
        jobs_payload={},
        registry_payload={},
        experiment_progress_payload=payload,
    )
    client.app.state.ai_model_ops_client = stub

    response = client.get("/ai-model-ops/experiments/progress")
    assert response.status_code == 200
    assert response.json() == payload
    assert stub.experiment_progress_calls == 1

    compat_response = client.get("/api/ai-model-ops/experiments/progress")
    assert compat_response.status_code == 200
    assert compat_response.json() == payload
    assert stub.experiment_progress_calls == 2


def test_get_registry_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    registry_payload = {"models": {"trend": {"latest": "1.0.0"}}}
    stub = StubModelOpsClient(jobs_payload={}, registry_payload=registry_payload)
    client.app.state.ai_model_ops_client = stub

    response = client.get("/ai-model-ops/registry")
    assert response.status_code == 200
    assert response.json() == registry_payload
    assert stub.registry_calls == 1

    compat_response = client.get("/api/ai-model-ops/registry")
    assert compat_response.status_code == 200
    assert compat_response.json() == registry_payload
    assert stub.registry_calls == 2


def test_get_fusion_defaults_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    payload = {
        "defaults": {
            "horizon": "24h",
            "lookback": "7d",
            "fusionStrategy": "late",
            "window": "1h",
        },
        "synthetic": {"maxRows": 1000, "noiseLevel": 0.1, "seasonalResample": None},
    }
    stub = StubModelOpsClient(
        jobs_payload={},
        registry_payload={},
        fusion_defaults_payload=payload,
    )
    client.app.state.ai_model_ops_client = stub

    response = client.get("/ai-model-ops/fusion/defaults")
    assert response.status_code == 200
    assert response.json() == payload
    assert stub.fusion_defaults_calls == 1

    compat_response = client.get("/api/ai-model-ops/fusion/defaults")
    assert compat_response.status_code == 200
    assert compat_response.json() == payload
    assert stub.fusion_defaults_calls == 2


def test_list_resource_templates_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    payload = {
        "templates": [
            {
                "id": "small",
                "name": "Small",
                "description": "Test",
                "resources": {"cpu": 2, "memoryGb": 8, "gpu": 0},
            }
        ]
    }
    stub = StubModelOpsClient(
        jobs_payload={},
        registry_payload={},
        resource_templates_payload=payload,
    )
    client.app.state.ai_model_ops_client = stub

    response = client.get("/ai-model-ops/resources/templates")
    assert response.status_code == 200
    assert response.json() == payload
    assert stub.resource_templates_calls == 1

    compat_response = client.get("/api/ai-model-ops/resources/templates")
    assert compat_response.status_code == 200
    assert compat_response.json() == payload
    assert stub.resource_templates_calls == 2


def test_stream_experiment_events_proxy(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    events = ["data: event-1\n\n", "data: event-2\n\n"]
    stub = StubModelOpsClient(
        jobs_payload={},
        registry_payload={},
        experiment_event_chunks=events,
    )
    client.app.state.ai_model_ops_client = stub

    with client.stream("GET", "/ai-model-ops/experiments/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        payload = b"".join(response.iter_bytes())
    assert payload == b"".join(chunk.encode() for chunk in events)
    assert stub.experiment_event_stream_calls == 1

    with client.stream(
        "GET", "/api/ai-model-ops/experiments/events"
    ) as compat_response:
        assert compat_response.status_code == 200
        assert compat_response.headers["content-type"].startswith(
            "text/event-stream"
        )
        compat_payload = b"".join(compat_response.iter_bytes())
    assert compat_payload == payload
    assert stub.experiment_event_stream_calls == 2


def test_job_event_history_pagination(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, store, _market_data_dir = ai_model_ops_app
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


def test_dataset_materialize_and_listing(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, manager, _store, _market_data_dir = ai_model_ops_app
    stub = StubModelOpsClient(jobs_payload={}, registry_payload={})
    client.app.state.ai_model_ops_client = stub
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


def test_toggle_synthetic_dataset_updates_flag(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    client, _manager, _store, _market_data_dir = ai_model_ops_app
    stub = StubModelOpsClient(jobs_payload={}, registry_payload={}, synthetic_enabled=False)
    client.app.state.ai_model_ops_client = stub

    response = client.post("/ai-model-ops/datasets/synthetic", json={"enabled": True})
    assert response.status_code == 200
    assert response.json() is True
    assert stub.toggle_calls == [True]

    listing = client.get("/ai-model-ops/datasets/splits")
    assert listing.status_code == 200
    listing_payload = listing.json()
    assert listing_payload["syntheticEnabled"] is True
    assert listing_payload["defaults"]["defaultSymbol"]
    assert listing_payload["defaults"]["defaultInterval"]
    assert stub.synthetic_status_calls == 1


@pytest.mark.skipif(pa is None or pq is None, reason="pyarrow is required for parquet-backed datasets")
def test_generate_dataset_split_from_local_cache(
    ai_model_ops_app: Tuple[TestClient, DatasetManager, JobEventStore, Path]
) -> None:
    if pa is None or pq is None:  # pragma: no cover - handled by skip marker
        pytest.skip("pyarrow is not available")

    client, manager, _store, market_data_dir = ai_model_ops_app
    stub = StubModelOpsClient(jobs_payload={}, registry_payload={})
    client.app.state.ai_model_ops_client = stub

    dataset_dir = market_data_dir / "bar_1h" / "BTC-USDT" / "2024" / "01" / "01"
    dataset_dir.mkdir(parents=True, exist_ok=True)

    start = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    records = [
        {
            "symbol": "BTC-USDT",
            "timestamp": start + timedelta(hours=index),
            "open": float(index + 1),
            "high": float(index + 1.5),
            "low": float(index + 0.5),
            "close": float(index + 1),
            "volume": float(100 + index),
        }
        for index in range(5)
    ]

    schema = pa.schema(
        [
            pa.field("symbol", pa.string()),
            pa.field("timestamp", pa.timestamp("us", tz="UTC")),
            pa.field("open", pa.float64()),
            pa.field("high", pa.float64()),
            pa.field("low", pa.float64()),
            pa.field("close", pa.float64()),
            pa.field("volume", pa.float64()),
        ]
    )
    table = pa.Table.from_pylist(records, schema=schema)
    file_path = dataset_dir / "20240101T000000-20240101T050000.parquet"
    pq.write_table(table, file_path)

    response = client.post(
        "/ai-model-ops/datasets/splits",
        json={
            "symbol": "BTC-USDT",
            "interval": "1h",
            "lookback": 3,
            "split": DatasetSplit.TRAIN.value,
        },
    )
    assert response.status_code == 201
    split_payload = response.json()
    assert split_payload["id"] == DatasetSplit.TRAIN.value
    assert split_payload["rows"] == 3
    assert split_payload["featureCount"] > 0
    assert split_payload["lookbackWindow"] == "3 bars"
    assert split_payload["interval"] == "1h"
    assert split_payload["startAt"]
    assert split_payload["endAt"]
    assert isinstance(split_payload["features"], list)
    assert split_payload["features"]

    listing = client.get("/ai-model-ops/datasets/splits")
    assert listing.status_code == 200
    listing_payload = listing.json()
    assert listing_payload["syntheticEnabled"] is False
    assert len(listing_payload["splits"]) == 1
    listed_split = listing_payload["splits"][0]
    assert listed_split["symbol"] == "BTC-USDT"
    assert listed_split["rows"] == 3
    assert listed_split["interval"] == "1h"
    assert listed_split["features"]
    assert listing_payload["defaults"]["sequenceLength"] > 0
    assert stub.synthetic_status_calls >= 1

    feature_response = client.get(
        f"/ai-model-ops/datasets/splits/{DatasetSplit.TRAIN.value}/features"
    )
    assert feature_response.status_code == 200
    feature_payload = feature_response.json()
    assert not feature_payload.get("warnings")
    statistics = {entry["feature"]: entry for entry in feature_payload.get("statistics", [])}
    assert "close" in statistics
    close_stats = statistics["close"]
    assert close_stats["max"] == pytest.approx(5.0, rel=1e-6)
