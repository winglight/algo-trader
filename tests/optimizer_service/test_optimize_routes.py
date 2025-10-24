from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service.application import create_app
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.resources import OptimizerServiceResources
from src.optimizer_service.plan_repository import OPTIMIZER_PLANS_SCHEMA
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA
from src.optimizer_service.schemas import PLAN_REPORT_SCHEMA_VERSION


def _create_dom_files(base: Path) -> None:
    partitions = [
        ("2024-05-20", datetime(2024, 5, 20, 9, 0, 0)),
        ("2024-05-21", datetime(2024, 5, 21, 9, 15, 0)),
    ]
    for date_label, timestamp in partitions:
        date_path = timestamp.strftime("%Y/%m/%d")
        dom_root = base / "dom" / "ES" / date_path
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

    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async def setup_schema() -> None:
        async with engine.begin() as session:
            await session.execute(OPTIMIZER_JOBS_SCHEMA)
            await session.execute(
                OPTIMIZER_PLANS_SCHEMA.replace("AUTO_INCREMENT", "AUTOINCREMENT")
            )

    asyncio.run(setup_schema())

    resources = OptimizerServiceResources(database_factory=lambda: engine)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        metadata = client.get("/optimize/metadata")
        assert metadata.status_code == 200
        body = metadata.json()
        expected_base_metrics = [
            "obi5",
            "ofi",
            "trend_score",
            "cvd",
            "mid_price",
            "bid_volume",
            "ask_volume",
            "delta_volume",
        ]
        expected_feature_metrics = [
            "stacking",
            "pulling",
            "wall",
            "cancel_rate",
            "absorption",
            "sweep",
            "fake_breakout",
            "wall_pull_no_follow",
            "obi_ofi_reversal",
            "spread",
            "pressure_ratio",
            "order_imbalance",
            "sweep_rate",
            "depth_score",
        ]
        assert body["base_metrics"] == expected_base_metrics
        assert body["feature_metrics"] == expected_feature_metrics
        assert body["algorithms"]

        symbols = client.get("/optimize/dom/symbols")
        assert symbols.json()["symbols"] == ["ES"]

        coverage = client.get("/optimize/dom/coverage", params={"symbol": "ES", "limit": 1})
        assert coverage.status_code == 200
        assert coverage.json()["symbol"] == "ES"

        empty_groups = client.get("/optimize/parameter-groups")
        assert empty_groups.status_code == 200
        assert empty_groups.json()["groups"] == {}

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
        report_meta = report_payload["report"]["meta"]
        assert report_meta["schema_version"] == PLAN_REPORT_SCHEMA_VERSION
        assert report_meta["top_combination_limit"] == settings.topk_summary_limit
        report_body = report_payload["report"]["report"]
        assert "top_combinations" in report_body
        assert "combinations_uri" in report_body

        reports = client.get(f"/optimize/plans/{plan_id}/reports")
        assert reports.status_code == 200
        listed_report = reports.json()["reports"][0]
        assert listed_report["task_id"] == task_id
        assert listed_report["meta"]["schema_version"] == PLAN_REPORT_SCHEMA_VERSION
        assert "top_combinations" in listed_report["report"]
        assert "combinations_uri" in listed_report["report"]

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

    asyncio.run(engine.dispose())
