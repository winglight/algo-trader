from __future__ import annotations

from fastapi.testclient import TestClient

from src.backtest_service.application import create_app


def test_backtest_runs_report_and_compare_endpoints() -> None:
    app = create_app()
    with TestClient(app) as client:
        run_a = client.post(
            "/backtest/runs",
            json={
                "strategy_name": "PairMnqNvda",
                "symbols": ["MNQ", "NVDA"],
                "timeframe": "1m",
                "bar_count": 120,
            },
        )
        assert run_a.status_code == 201
        run_a_id = run_a.json()["run"]["run_id"]

        run_b = client.post(
            "/backtest/runs",
            json={
                "strategy_name": "CandleMes",
                "symbols": ["MES"],
                "timeframe": "5m",
                "bar_count": 240,
            },
        )
        assert run_b.status_code == 201
        run_b_id = run_b.json()["run"]["run_id"]

        runs = client.get("/backtest/runs")
        assert runs.status_code == 200
        assert runs.json()["total"] >= 2

        report = client.get(f"/backtest/runs/{run_a_id}/report")
        assert report.status_code == 200
        assert report.json()["run_id"] == run_a_id
        assert isinstance(report.json()["trades"], list)

        events = client.get(f"/backtest/runs/{run_a_id}/events")
        assert events.status_code == 200
        assert events.json()["total"] >= 1

        trades = client.get(f"/backtest/runs/{run_a_id}/trades")
        assert trades.status_code == 200
        assert trades.json()["run_id"] == run_a_id

        logs = client.get(f"/backtest/runs/{run_a_id}/logs")
        assert logs.status_code == 200
        assert logs.json()["run_id"] == run_a_id

        compare = client.post("/backtest/compare", json={"run_ids": [run_a_id, run_b_id]})
        assert compare.status_code == 200
        compare_payload = compare.json()
        assert len(compare_payload["items"]) == 2
        assert compare_payload["best_run_id"] in {run_a_id, run_b_id}
