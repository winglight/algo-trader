from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from ati_shared_sdk.common.orders_api import OrderServiceClient
from src.orders.models import OrderQuery, OrderRecord, OrderStatus
from src.orders.routes import orders as orders_routes
from src.server.order_history_client import GatewayOrderServiceClient
from src.server.routes import orders as proxy_routes


class _CaptureRepository:
    def __init__(self) -> None:
        self.queries: list[OrderQuery] = []

    async def list(self, query: OrderQuery) -> list[OrderRecord]:
        self.queries.append(query)
        return [OrderRecord(id=1, symbol="TEST", status=OrderStatus.FILLED)]

    async def count(self, query: OrderQuery) -> int:
        self.queries.append(query)
        return 1


@pytest.fixture
def orders_app(monkeypatch):
    repository = _CaptureRepository()
    app = FastAPI()
    app.include_router(orders_routes.router)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    monkeypatch.setattr(orders_routes, "_get_repository", lambda _request: repository)
    return app, repository


@pytest.mark.parametrize("expected", list(OrderStatus))
@pytest.mark.parametrize("spelling", ["canonical", "uppercase", "lowercase", "member_name"])
def test_status_query_normalizes_known_order_states(orders_app, expected, spelling):
    app, repository = orders_app
    values = {
        "canonical": expected.value,
        "uppercase": expected.value.upper(),
        "lowercase": expected.value.lower(),
        "member_name": expected.name,
    }
    with TestClient(app) as client:
        response = client.get("/orders", params={"status": values[spelling]})

    assert response.status_code == 200, response.text
    assert len(repository.queries) == 2
    assert all(query.statuses == [expected] for query in repository.queries)
    assert response.json()["items"][0]["status"] == "Filled"


def test_status_query_combines_and_deduplicates_legacy_alias(orders_app):
    app, repository = orders_app
    with TestClient(app) as client:
        response = client.get(
            "/orders",
            params=[
                ("status", "FILLED"),
                ("status", "Filled"),
                ("status", "PENDING_SUBMIT"),
                ("statuses", "filled"),
                ("statuses", "API_CANCELLED"),
            ],
        )

    assert response.status_code == 200, response.text
    assert repository.queries[0].statuses == [
        OrderStatus.FILLED,
        OrderStatus.PENDING_SUBMIT,
        OrderStatus.API_CANCELLED,
    ]


def test_omitted_status_preserves_unfiltered_query(orders_app):
    app, repository = orders_app
    with TestClient(app) as client:
        response = client.get("/orders")
    assert response.status_code == 200
    assert repository.queries[0].statuses is None


@pytest.mark.parametrize("value", ["not_a_status", "", "Filled,Submitted", "WORKING"])
@pytest.mark.parametrize("parameter,expected_status", [("status", 422), ("statuses", 400)])
def test_invalid_status_is_rejected_without_querying_repository(
    orders_app, parameter, expected_status, value
):
    app, repository = orders_app
    with TestClient(app) as client:
        response = client.get("/orders", params=[("status", "Filled"), (parameter, value)])
    assert response.status_code == expected_status
    assert repository.queries == []


def test_query_openapi_keeps_canonical_order_status_values(orders_app):
    app, _ = orders_app
    assert app.openapi()["components"]["schemas"]["OrderStatus"]["enum"] == [
        member.value for member in OrderStatus
    ]


def test_shared_order_status_enum_remains_strict_outside_read_query():
    with pytest.raises(ValueError):
        OrderStatus("FILLED")


@pytest.mark.parametrize('scope', ['all', 'active'])
def test_gateway_and_real_service_client_accept_uppercase_filter(orders_app, monkeypatch, scope):
    downstream, repository = orders_app
    gateway = FastAPI()
    gateway.include_router(proxy_routes.router)
    now = datetime.now(timezone.utc)
    gateway.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username="tester", roles=(), issued_at=now, expires_at=now + timedelta(minutes=5)
    )
    monkeypatch.setattr(proxy_routes, "require_service_license", lambda *_args, **_kwargs: None)

    async def scenario():
        service_client = OrderServiceClient(
            "http://orders-test", transport=httpx.ASGITransport(app=downstream), retry_attempts=0
        )
        gateway.state.orders_client = service_client
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway), base_url="http://gateway-test"
            ) as client:
                return await client.get("/orders", params={"status": "FILLED", "scope": scope,
                                                          "symbol": "QQQ", "strategy": "strategy43"})
        finally:
            await service_client.aclose()

    response = asyncio.run(scenario())
    assert response.status_code == 200, response.text
    assert repository.queries[0].statuses == [OrderStatus.FILLED]
    assert repository.queries[0].active_only is (scope == 'active')
    assert repository.queries[0].symbol == 'QQQ'
    assert repository.queries[0].strategy == 'strategy43'
    assert response.json()["items"][0]["status"] == "Filled"


def test_gateway_sorted_orders_subtotal_only_the_returned_page(orders_app, monkeypatch):
    downstream, repository = orders_app
    gateway = FastAPI()
    gateway.include_router(proxy_routes.router)
    now = datetime.now(timezone.utc)
    gateway.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username="tester", roles=(), issued_at=now, expires_at=now + timedelta(minutes=5)
    )
    timestamps = {1: "2026-12-19 01:20:00", 2: "2026-12-19 01:10:00", 4: "2026-12-19 01:20:00"}
    rows = [
        OrderRecord(id=i, symbol="MNQ", status=OrderStatus.FILLED if i != 5 else OrderStatus.SUBMITTED,
                    executed_at=timestamps.get(i), commission=0.61 if i != 5 else 1000,
                    pnl={1: 0, 2: 4.5, 3: None, 4: -2, 5: 999}[i])
        for i in (1, 2, 3, 4, 5)
    ]

    async def list_for_api(query, *, paginate):
        assert not paginate
        assert query.symbol == "MNQ"
        return rows

    monkeypatch.setattr(repository, "list_for_api", list_for_api, raising=False)

    class OrderReadTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            assert request.url.path != "/healthz"
            return await super().handle_async_request(request)

    async def scenario():
        service_client = GatewayOrderServiceClient(
            "http://orders-test", transport=OrderReadTransport(app=downstream), retry_attempts=0
        )
        gateway.state.orders_client = service_client
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway), base_url="http://gateway-test"
            ) as client:
                params = {"view": "workspace", "symbol": "MNQ", "status": "Filled", "page_size": 2}
                cases = [("executed_at", "desc", 1), ("executed_at", "desc", 2),
                         ("executed_at", "asc", 2), ("pnl", "desc", 1), ("pnl", "asc", 1),
                         ("pnl", "asc", 3)]
                return [await client.get("/orders", params={
                    **params, "sort_by": field, "sort_direction": direction, "page": page,
                }) for field, direction, page in cases]
        finally:
            await service_client.aclose()

    responses = asyncio.run(scenario())
    cases = [([4, 1], -2), ([2, 3], 4.5), ([1, 3], 0), ([2, 1], 4.5), ([4, 1], -2), ([], None)]
    for response, (expected_ids, expected_pnl) in zip(responses, cases, strict=True):
        assert response.status_code == 200, response.text
        payload = response.json()
        assert [row["id"] for row in payload["items"]] == expected_ids
        assert payload["total"] == 4
        assert payload["subtotal"] == ({"pnl": expected_pnl, "commission": -1.22} if expected_ids else {})


@pytest.mark.parametrize('requested,expected', [('Submitted', [2]), ('Filled', [1])])
def test_workspace_status_filters_authoritative_projection_before_pagination(orders_app, monkeypatch, requested, expected):
    app, repository = orders_app
    records = [OrderRecord(id=1, symbol='TEST', status=OrderStatus.SUBMITTED),
               OrderRecord(id=2, symbol='TEST', status=OrderStatus.SUBMITTED)]
    async def read(query, *, paginate=True):
        assert query.statuses is None
        assert paginate is False
        return records
    async def enrich(_repository, _records, payloads):
        payloads[0]['status'] = 'Filled'  # Native option ledger can promote a legacy submitted row.
    monkeypatch.setattr(repository, 'list_for_api', read, raising=False)
    monkeypatch.setattr(orders_routes, 'enrich_order_payloads', enrich)
    with TestClient(app) as client:
        response = client.get('/orders', params={'view':'workspace', 'status':requested, 'page_size':1})
    assert response.status_code == 200
    assert [row['id'] for row in response.json()['items']] == expected
    assert response.json()['total'] == 1
    assert response.json()['has_next'] is False
    assert records[0].status is OrderStatus.SUBMITTED  # This remains a read projection.
