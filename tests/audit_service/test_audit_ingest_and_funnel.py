from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.audit_service.application import create_app


def _build_event(*, event_id: str, stage: str, level: str = "info") -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": f"{stage}.event",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "strategy",
        "stage": stage,
        "level": level,
        "correlation_id": "corr-1",
        "strategy_id": "strategy-1",
        "symbols": ["MNQ", "NVDA"],
        "client_id": "svc-a",
        "session_id": "session-a",
        "params": {"k": "v"},
    }


def test_audit_ingest_and_funnel_flow() -> None:
    app = create_app()

    with TestClient(app) as client:
        payload = {
            "events": [
                _build_event(event_id="evt-1", stage="infra", level="info"),
                _build_event(event_id="evt-2", stage="market_data", level="warn"),
                _build_event(event_id="evt-3", stage="strategy", level="info"),
                _build_event(event_id="evt-4", stage="risk", level="error"),
                _build_event(event_id="evt-5", stage="order", level="info"),
            ]
        }
        response = client.post("/audit/events/ingest", json=payload)
        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] == 5
        assert body["dropped"] == 0
        assert body["issues_detected"] == 2

        duplicate_response = client.post(
            "/audit/events/ingest",
            json={"events": [_build_event(event_id="evt-1", stage="infra", level="info")]},
        )
        assert duplicate_response.status_code == 200
        duplicate_body = duplicate_response.json()
        assert duplicate_body["accepted"] == 0
        assert duplicate_body["dropped"] == 1

        funnel_response = client.get("/audit/funnel")
        assert funnel_response.status_code == 200
        funnel = funnel_response.json()
        assert funnel["total_events"] == 5

        stages = {item["stage"]: item for item in funnel["stages"]}
        assert stages["infra"]["total"] == 1
        assert stages["market_data"]["total"] == 1
        assert stages["market_data"]["errors"] == 1
        assert stages["strategy"]["total"] == 1
        assert stages["risk"]["errors"] == 1
        assert stages["order"]["total"] == 1


def test_audit_ai_analyze_and_reports() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={
                "events": [
                    _build_event(event_id="evt-ai-1", stage="order", level="error"),
                    _build_event(event_id="evt-ai-2", stage="order", level="info"),
                ]
            },
        )
        assert ingest_response.status_code == 200

        analyze_response = client.post("/audit/ai/analyze", json={})
        assert analyze_response.status_code == 200
        report = analyze_response.json()
        assert report["id"].startswith("report:")
        assert isinstance(report.get("summary"), str)

        reports_response = client.get("/audit/ai/reports")
        assert reports_response.status_code == 200
        reports = reports_response.json()
        assert reports["total"] >= 1
        assert reports["items"][0]["id"] == report["id"]
