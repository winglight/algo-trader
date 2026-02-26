from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.audit_service.application import create_app


def _issue_event(event_id: str, level: str = "error") -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "orders.submit.failed",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "orders",
        "stage": "order",
        "level": level,
        "params": {"reason": "simulated"},
    }


def test_issue_detection_and_resolve() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_issue_event("issue-evt-1", level="error")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 1
        issue = payload["items"][0]
        assert issue["status"] == "open"
        assert issue["event_id"] == "issue-evt-1"

        resolve_response = client.post(f"/audit/issues/{issue['id']}/resolve")
        assert resolve_response.status_code == 200
        resolved = resolve_response.json()["issue"]
        assert resolved["status"] == "resolved"
        assert resolved["resolved_at"] is not None

        list_resolved = client.get("/audit/issues", params={"status": "resolved"})
        assert list_resolved.status_code == 200
        resolved_payload = list_resolved.json()
        assert resolved_payload["total"] == 1


def test_resolve_missing_issue_returns_404() -> None:
    app = create_app()

    with TestClient(app) as client:
        response = client.post("/audit/issues/issue:missing/resolve")
        assert response.status_code == 404
