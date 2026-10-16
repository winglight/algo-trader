from __future__ import annotations

from fastapi.testclient import TestClient
from datetime import datetime, timezone

from src.audit_service import api as audit_api
from src.audit_service.application import create_app


def test_collector_stats_endpoint_unconfigured() -> None:
    app = create_app()

    with TestClient(app) as client:
        app.state.audit_collector_url = None
        response = client.get("/audit/collector/stats")
        assert response.status_code == 200
        payload = response.json()
        assert payload["available"] is False
        assert "discovery unavailable" in (payload.get("detail") or "")


def test_collector_stats_endpoint_success(monkeypatch) -> None:
    monkeypatch.setenv("AUDIT_COLLECTOR_URL", "http://collector.test:8110")
    monkeypatch.setenv("AUDIT_COLLECTOR_TIMEOUT_SECONDS", "1.5")
    app = create_app()
    def _fake_fetch(url: str, timeout_seconds: float) -> dict[str, object]:
        assert timeout_seconds > 0
        if url.endswith("/watchdog/collect/stats"):
            return {
                "request_count": 8,
                "accepted": 64,
                "dropped": 2,
                "forwarded": 60,
                "forward_failures": 1,
                "recent_forward_failures": [
                    {
                        "at": "2026-02-26T13:03:00Z",
                        "reason": "POST http://collector.test:8109/audit/events/ingest timed out after 1.5s",
                        "method": "POST",
                        "operation": "forward_audit_events",
                        "target_url": "http://collector.test:8109/audit/events/ingest",
                        "timeout_seconds": 1.5,
                        "error_type": "TimeoutError",
                        "error_message": "timed out",
                        "batch_size": 2,
                        "sample_events": [
                            {
                                "event_id": "evt-1",
                                "event_name": "http.request.completed",
                                "service": "strategy",
                                "stage": "strategy",
                                "route": "/strategies/13/runtime",
                            }
                        ],
                    }
                ],
                "queue_size": 3,
                "restored": 4,
                "last_forward_at": "2026-02-26T13:00:00Z",
                "audit_ingest_url": "http://audit-service:8109/audit/events/ingest",
            }
        if url.endswith("/watchdog/collect/healthz"):
            return {
                "collector_enabled": True,
            }
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(audit_api, "_fetch_json", _fake_fetch)

    with TestClient(app) as client:
        response = client.get("/audit/collector/stats")
        assert response.status_code == 200
        payload = response.json()
        assert payload["available"] is True
        assert payload["collector_url"] == "http://collector.test:8110"
        assert payload["request_count"] == 8
        assert payload["accepted"] == 64
        assert payload["forwarded"] == 60
        assert payload["queue_size"] == 3
        assert payload["collector_enabled"] is True
        assert len(payload["recent_forward_failures"]) == 1
        failure = payload["recent_forward_failures"][0]
        assert failure["target_url"] == "http://collector.test:8109/audit/events/ingest"
        assert failure["timeout_seconds"] == 1.5



def test_collector_stats_discovers_registered_endpoint_paths(monkeypatch) -> None:
    from ati_shared_sdk.common.discovery import ServiceInstance
    class Discovery:
        async def get_service(self, name):
            assert name == 'audit-collector'
            return ServiceInstance(name=name, url='http://registered:9876', status='online', updated_at=datetime.now(timezone.utc).isoformat(), metadata={'audit_collector': {'version': 1, 'stats_path': '/v1/stats', 'health_path': '/v1/health'}})
    urls = []
    def fetch(url, timeout):
        urls.append(url)
        return {'accepted': 7, 'request_count': 1} if url.endswith('/stats') else {'collector_enabled': True}
    monkeypatch.setattr(audit_api, '_fetch_json', fetch)
    app = create_app()
    with TestClient(app) as client:
        app.state.audit_collector_url = None
        app.state.audit_collector_discovery = Discovery()
        payload = client.get('/audit/collector/stats').json()
        assert payload['available'] is True
        assert payload['accepted'] == 7
        assert set(urls) == {'http://registered:9876/v1/stats', 'http://registered:9876/v1/health'}


def test_collector_stats_discovery_failure_is_visible_not_healthy_zero(monkeypatch) -> None:
    class Discovery:
        async def get_service(self, name):
            raise RuntimeError('redis unavailable')
    app = create_app()
    with TestClient(app) as client:
        app.state.audit_collector_url = None
        app.state.audit_collector_discovery = Discovery()
        payload = client.get('/audit/collector/stats').json()
        assert payload['available'] is False
        assert 'discovery unavailable' in payload['detail']
