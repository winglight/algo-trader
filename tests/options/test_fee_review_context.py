"""Fee review uses economic identity, never nullable basket connection metadata."""

from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.application import create_app
from src.options_service.service import LocalOptionsService


@pytest.fixture
def fixture():
    async def read(basket, subject):
        if basket != "basket" or subject != "owner":
            raise OptionDomainError("BASKET_NOT_FOUND", "Basket was not found.", status=404)
        return {"execution_target": None}

    repo = N(read=AsyncMock(side_effect=read), operation_id=lambda *args: "stable-command")
    orders = N(
        pending_fees=AsyncMock(return_value={"fees": []}),
        allocate_fee=AsyncMock(return_value={"accepted": True}),
    )
    service = LocalOptionsService.__new__(LocalOptionsService)
    service.repository, service.orders = repo, orders
    service.guard = N(current=AsyncMock(side_effect=AssertionError("No live binding lookup")))
    app = create_app(service, jwt_secret="isolated-secret", worker_enabled=False)
    token = create_access_token(
        "owner", secret="isolated-secret", expire_minutes=5, roles=["admin"]
    )
    return TestClient(app, headers={"Authorization": "Bearer " + token}), service


def test_new_basket_pending_reaches_orders_without_context(fixture):
    client, service = fixture
    response = client.get("/options-api/v1/baskets/basket/fees/pending?fill_id=fill")
    assert response.status_code == 200, response.text
    query = service.orders.pending_fees.call_args.args[0]
    assert query.fill_id == "fill"
    assert "context" not in query.model_dump(mode="json")
    service.guard.current.assert_not_awaited()


def test_new_basket_allocate_reaches_orders_without_context(fixture):
    client, service = fixture
    response = client.post(
        "/options-api/v1/baskets/basket/fees/allocate",
        headers={"Idempotency-Key": "review"},
        json=dict(
            fee_key="a" * 64,
            fee_hash="b" * 64,
            fill_id="fill",
            expected_fee_revision=0,
            reason="Verified statement",
        ),
    )
    assert response.status_code == 200, response.text
    command = service.orders.allocate_fee.call_args.args[0]
    assert command.reviewed_by == "owner"
    assert command.command_id == "fee_review_stable-command"
    assert "context" not in command.model_dump(mode="json")


def test_wrong_user_or_basket_cannot_reach_orders(fixture):
    client, service = fixture
    for path, headers in [
        ("other", {}),
        (
            "basket",
            {
                "Authorization": "Bearer "
                + create_access_token(
                    "other", secret="isolated-secret", expire_minutes=5, roles=["admin"]
                )
            },
        ),
    ]:
        response = client.get(f"/options-api/v1/baskets/{path}/fees/pending", headers=headers)
        assert response.status_code == 404
    service.orders.pending_fees.assert_not_awaited()


def test_authentication_and_payload_validation_still_apply(fixture):
    client, service = fixture
    assert (
        client.get(
            "/options-api/v1/baskets/basket/fees/pending", headers={"Authorization": ""}
        ).status_code
        == 401
    )
    response = client.post(
        "/options-api/v1/baskets/basket/fees/allocate",
        headers={"Idempotency-Key": "review"},
        json=dict(
            context={"account_id": "caller-selected"},
            fee_key="a" * 64,
            fee_hash="b" * 64,
            fill_id="fill",
            expected_fee_revision=0,
            reason="review",
        ),
    )
    assert response.status_code == 422
    service.orders.allocate_fee.assert_not_awaited()
