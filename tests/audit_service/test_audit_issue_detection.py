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


def _dom_refresh_rejected_warn_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "log.warning",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "strategy",
        "stage": "strategy_pipeline",
        "level": "warn",
        "params": {
            "message": "DOM service declined refresh request",
            "telemetry_details": {
                "refresh_reason": "Awaiting first DOM snapshot",
                "coordinator_refresh_attempted": True,
                "coordinator_refresh_succeeded": True,
                "cause_code": "strategy/dom_refresh_rejected",
                "cause_category": "strategy",
            },
        },
    }


def _account_not_ready_warn_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "log.warning",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "strategy",
        "stage": "strategy_pipeline",
        "level": "warn",
        "params": {
            "message": "Failed to subscribe to account service updates; positions may be stale",
            "exception": "src.server.account.AccountServiceUnavailable: Account service is not ready",
        },
    }


def _strategy_client_rebuild_warn_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "log.warning",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "strategy_pipeline",
        "level": "warn",
        "params": {
            "message": "strategy.client.rebuild url_changed=True missing_method=False current_url= target_url=http://strategy-service:8104",
        },
    }


def _market_kline_503_error_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.error",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "api_gateway",
        "level": "error",
        "params": {
            "method": "GET",
            "route": "/market/kline",
            "status_code": 503,
            "error_detail": "Market service temporarily unavailable",
        },
    }


def _llm_templates_503_error_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.error",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "api_gateway",
        "level": "error",
        "params": {
            "method": "GET",
            "route": "/llm/templates",
            "status_code": 503,
            "error_detail": "Strategy service temporarily unavailable",
        },
    }


def _page_candles_503_error_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.error",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "strategy_pipeline",
        "level": "error",
        "params": {
            "method": "GET",
            "route": "/strategies/5/candles",
            "status_code": 503,
            "latency_ms": 15866.035,
            "request_id": None,
            "correlation_id": None,
            "query": {"interval": "5m"},
            "error_detail": "None",
            "failure_category": "server_error",
        },
    }


def _page_subscription_start_503_error_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.error",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "market_data_pipeline",
        "level": "error",
        "params": {
            "method": "POST",
            "route": "/market/subscription/start",
            "status_code": 503,
            "latency_ms": 8081.106,
            "request_id": None,
            "correlation_id": None,
            "failure_category": "server_error",
            "error_detail": "subscription start failed",
        },
    }


def _internal_service_503_error_event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.error",
        "event_time": datetime.now(timezone.utc).isoformat(),
        "service": "server",
        "stage": "strategy_pipeline",
        "level": "error",
        "params": {
            "method": "GET",
            "route": "/strategies/runtime",
            "status_code": 503,
            "request_id": "req-123",
            "correlation_id": "corr-123",
            "caller_service": "strategy",
            "failure_category": "server_error",
            "error_detail": "upstream unavailable",
        },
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

        outside_range = client.get(
            "/audit/issues",
            params={
                "status": "open",
                "from": "2099-01-01T00:00:00Z",
                "to": "2099-01-02T00:00:00Z",
            },
        )
        assert outside_range.status_code == 200
        assert outside_range.json() == {"items": [], "total": 0}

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


def test_dom_refresh_recovered_warning_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_dom_refresh_rejected_warn_event("dom-warn-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_account_not_ready_warning_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_account_not_ready_warn_event("account-not-ready-warn-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_strategy_client_rebuild_warning_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_strategy_client_rebuild_warn_event("strategy-client-rebuild-warn-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_market_kline_503_error_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_market_kline_503_error_event("market-kline-503-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_llm_templates_503_error_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_llm_templates_503_error_event("llm-templates-503-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_page_candles_503_error_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_page_candles_503_error_event("page-candles-503-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_page_subscription_start_503_error_not_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_page_subscription_start_503_error_event("page-sub-start-503-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 0


def test_internal_service_503_error_still_marked_as_issue() -> None:
    app = create_app()

    with TestClient(app) as client:
        ingest_response = client.post(
            "/audit/events/ingest",
            json={"events": [_internal_service_503_error_event("internal-503-evt-1")]},
        )
        assert ingest_response.status_code == 200

        list_open = client.get("/audit/issues", params={"status": "open"})
        assert list_open.status_code == 200
        payload = list_open.json()
        assert payload["total"] == 1
