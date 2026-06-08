from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.middleware import RequestIdMiddleware
from src.server.orders import OrderRecordPayload
from src.server.routes import orders as orders_routes
from src.server.security import AuthenticatedUser, get_current_user


class _CaptureClient:
    def __init__(self) -> None:
        self.payload: dict[str, object] | None = None
        self.requested_order_id: int | None = None

    async def submit_order(self, payload: dict[str, object]) -> OrderRecordPayload:
        self.payload = dict(payload)
        return OrderRecordPayload.model_validate(
            {
                "id": 101,
                "symbol": payload["symbol"],
                "status": "Submitted",
                "side": payload.get("side"),
                "quantity": payload.get("quantity"),
                "order_type": payload.get("order_type"),
            }
        )

    async def get_order(self, order_id: int) -> OrderRecordPayload:
        self.requested_order_id = order_id
        return OrderRecordPayload.model_validate(
            {
                "id": order_id,
                "symbol": "MNQ",
                "status": "Filled",
                "raw_payload": {"metadata": {"detail": True}},
            }
        )


def _user() -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username="tester",
        roles=(),
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )


def test_submit_order_uses_request_id_as_default_command_id() -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    app.include_router(orders_routes.router)

    capture = _CaptureClient()
    app.dependency_overrides[get_current_user] = _user

    app.state.orders_client = capture

    client = TestClient(app)
    response = client.post(
        "/orders",
        headers={"X-Request-ID": "req-submit-123"},
        json={
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "type": "LMT",
            "order_type": "LMT",
            "price": 24640,
            "limit_price": 24640,
            "destination": "GLOBEX",
            "sec_type": "FUT",
        },
    )

    assert response.status_code == 201
    assert capture.payload is not None
    assert capture.payload["command_id"] == "req-submit-123"
    assert capture.payload["exchange"] == "CME"
    assert capture.payload["order_type"] == "LMT"
    assert capture.payload["order_source"] == "manual"


def test_get_order_detail_proxies_single_order() -> None:
    app = FastAPI()
    app.include_router(orders_routes.router)

    capture = _CaptureClient()
    app.dependency_overrides[get_current_user] = _user
    app.state.orders_client = capture

    client = TestClient(app)
    response = client.get("/orders/101")

    assert response.status_code == 200
    assert capture.requested_order_id == 101
    assert response.json()["order"]["raw_payload"]["metadata"]["detail"] is True
