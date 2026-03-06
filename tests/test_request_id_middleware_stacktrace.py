from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.middleware import RequestIdMiddleware


def test_request_id_middleware_returns_stacktrace_payload_on_unhandled_exception() -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("boom")

    client = TestClient(app)
    response = client.get("/boom")

    assert response.status_code == 500
    payload = response.json()
    assert isinstance(payload.get("detail"), str)
    assert "Unhandled server exception" in payload["detail"]
    assert isinstance(payload.get("stacktrace"), str)
    assert "RuntimeError: boom" in payload["stacktrace"]
    assert isinstance(response.headers.get("X-Request-ID"), str)
