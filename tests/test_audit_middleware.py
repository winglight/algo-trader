from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from src.server.middleware import RequestIdMiddleware


class _Reporter:
    enabled = True

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit_nowait(self, **event: Any) -> str:
        self.events.append(event)
        return f"event-{len(self.events)}"


def test_audit_middleware_emits_completed_request_with_request_id() -> None:
    reporter = _Reporter()
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    install_audit_http_middleware(app, service="test", reporter=reporter)  # type: ignore[arg-type]

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    response = TestClient(app).get("/healthz", headers={"X-Request-ID": "req-1"})

    assert response.status_code == 200
    assert reporter.events[0]["event_name"] == "http.request.completed"
    assert reporter.events[0]["correlation_id"] == "req-1"
    assert reporter.events[0]["params"]["request_id"] == "req-1"
    assert reporter.events[0]["params"]["status_code"] == 200


def test_audit_middleware_captures_error_detail_without_call_next_wrapper() -> None:
    reporter = _Reporter()
    app = FastAPI()
    install_audit_http_middleware(app, service="test", reporter=reporter)  # type: ignore[arg-type]

    response = TestClient(app).get("/missing")

    assert response.status_code == 404
    assert reporter.events[0]["event_name"] == "http.request.failed"
    assert reporter.events[0]["level"] == "warn"
    assert reporter.events[0]["params"]["status_code"] == 404
    assert reporter.events[0]["params"]["error_detail"] == "Not Found"


def test_audit_middleware_emits_failed_request_when_app_raises() -> None:
    reporter = _Reporter()
    app = FastAPI()
    install_audit_http_middleware(app, service="test", reporter=reporter)  # type: ignore[arg-type]

    @app.get("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("boom")

    response = TestClient(app, raise_server_exceptions=False).get("/boom")

    assert response.status_code == 500
    assert reporter.events[0]["event_name"] == "http.request.failed"
    assert reporter.events[0]["level"] == "error"
    assert reporter.events[0]["params"]["status_code"] == 500
    assert reporter.events[0]["params"]["error"] == "boom"
