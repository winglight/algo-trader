from __future__ import annotations

from pathlib import Path
from datetime import datetime

from fastapi.testclient import TestClient

from src.optimizer_service.application import create_app
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.resources import OptimizerServiceResources


class _DummyRepository:
    async def list_jobs(self):  # pragma: no cover - trivial
        return []

    async def create(self, record):  # pragma: no cover - trivial
        return record

    async def update(self, record):  # pragma: no cover - trivial
        return record


def _create_dom_files(base: Path) -> None:
    partitions = [
        ("2024-05-20", datetime(2024, 5, 20, 9, 0, 0)),
        ("2024-05-21", datetime(2024, 5, 21, 9, 15, 0)),
    ]
    for date_label, timestamp in partitions:
        dom_root = base / "dom" / "symbol=ES" / f"date={date_label}"
        dom_root.mkdir(parents=True, exist_ok=True)
        try:
            import pyarrow as pa  # type: ignore[import-not-found]
            import pyarrow.parquet as pq  # type: ignore[import-not-found]

            table = pa.table(
                {
                    "subscription_id": ["ES-TEST"],
                    "symbol": ["ES"],
                    "exchange": ["CME"],
                    "currency": ["USD"],
                    "timestamp": [timestamp],
                    "mid_price": [4200.5],
                    "best_bid_price": [4200.0],
                    "best_ask_price": [4201.0],
                    "date": [date_label],
                }
            )
            file_name = f"dom-{date_label.replace('-', '')}.parquet"
            pq.write_table(table, dom_root / file_name)
        except Exception:
            file_name = f"dom-{date_label.replace('-', '')}.parquet"
            (dom_root / file_name).write_text("{}", encoding="utf-8")


def test_optimizer_optimize_routes(tmp_path, monkeypatch):
    storage_root = tmp_path / "storage"
    _create_dom_files(storage_root)
    monkeypatch.setenv("OPTIMIZER_MARKET_DATA_ROOT", str(storage_root))
    monkeypatch.setenv("OPTIMIZER_MARKET_DATA_DOM_SUBDIR", "dom")

    settings = OptimizerServiceSettings(
        strategy_output_dir=str(tmp_path / "strategies"),
        strategy_package="tests.generated",
    )

    resources = OptimizerServiceResources(repository=_DummyRepository())
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        metadata = client.get("/optimize/metadata")
        assert metadata.status_code == 200
        body = metadata.json()
        assert "base_metrics" in body and body["algorithms"]

        symbols = client.get("/optimize/dom/symbols")
        assert symbols.json()["symbols"] == ["ES"]

        coverage = client.get("/optimize/dom/coverage", params={"symbol": "ES", "limit": 1})
        assert coverage.status_code == 200
        assert coverage.json()["symbol"] == "ES"

        empty_groups = client.get("/optimize/parameter-groups")
        assert empty_groups.status_code == 200
        assert empty_groups.json()["groups"] == []

        data_range = client.get("/optimize/plans/data-range", params={"symbol": "ES"})
        assert data_range.status_code == 200
        assert data_range.json() == {"start_date": "2024-05-20", "end_date": "2024-05-21"}

        missing_range = client.get("/optimize/plans/data-range", params={"symbol": "NQ"})
        assert missing_range.status_code == 404

        created = client.post(
            "/optimize/plans",
            json={"name": "Plan A", "strategy": "dom", "symbol": "ES"},
        )
        assert created.status_code == 201
        plan_id = created.json()["plan"]["id"]

        updated = client.patch(
            f"/optimize/plans/{plan_id}",
            json={"name": "Plan A2", "frequency_minutes": 30},
        )
        assert updated.status_code == 200
        assert updated.json()["plan"]["name"] == "Plan A2"
        assert updated.json()["plan"]["frequency_minutes"] == 30

        listing = client.get("/optimize/plans")
        assert listing.status_code == 200
        assert listing.json()["plans"][0]["id"] == plan_id

        started = client.post(f"/optimize/plans/{plan_id}/start")
        assert started.status_code == 200
        assert started.json()["plan"]["is_active"] is True

        run = client.post(f"/optimize/plans/{plan_id}/run")
        assert run.status_code == 200
        report_payload = run.json()
        task_id = report_payload["report"]["task_id"]
        assert report_payload["plan"]["id"] == plan_id

        reports = client.get(f"/optimize/plans/{plan_id}/reports")
        assert reports.status_code == 200
        assert reports.json()["reports"][0]["task_id"] == task_id

        stopped_task = client.post(f"/optimize/tasks/{task_id}/stop")
        assert stopped_task.status_code == 200
        assert stopped_task.json()["accepted"] is True

        stopped_plan = client.post(f"/optimize/plans/{plan_id}/stop")
        assert stopped_plan.status_code == 200
        assert stopped_plan.json()["plan"]["is_active"] is False

        strategy = client.post(
            "/optimize/strategies",
            json={"strategy_name": "GeneratedStrategy", "base_parameters": {"symbol": "ES"}},
        )
        assert strategy.status_code == 201
        generated_path = Path(strategy.json()["file_path"])
        assert generated_path.exists()

        delete = client.delete(f"/optimize/plans/{plan_id}")
        assert delete.status_code == 200
        assert delete.json()["deleted"] is True

        after_delete = client.get("/optimize/plans")
        assert after_delete.json()["plans"] == []

        compat_metadata = client.get("/api/optimize/metadata")
        assert compat_metadata.status_code == 200
