"""OAuth -> Gateway Audit proxy -> real Audit repository, without external services."""

import asyncio
from urllib.parse import parse_qs, urlsplit

import httpx
import jsonschema
import pytest
from fastapi import FastAPI, HTTPException

from src.audit_service.api import router as audit_api
from src.audit_service.repository import AuditRepository
from src.audit_service.schemas import AuditEvent
from src.server import business_automation as business
from src.server.routes import audit as audit_proxy
from tests import test_local_automation as fixtures
from tests.test_local_automation import delegated, rpc, result

app = fixtures.app
client = fixtures.client
hub = fixtures.hub


def event(identity, *, stage="order", strategy="strategy-1", correlation="corr-1", time="2026-11-14T08:00:00Z", level="error", upstream=None):
    return AuditEvent(
        event_id=identity, event_name="log.error" if level == "error" else "signal.created",
        event_time=time, service="orders" if stage == "order" else stage, stage=stage,
        strategy_id=strategy, correlation_id=correlation, level=level, upstream_event_id=upstream,
        params={"message": "fixture failure"},
    )


@pytest.fixture
def audit(hub, monkeypatch):
    native = FastAPI()
    repository = AuditRepository()
    native.state.audit_repository = repository
    native.include_router(audit_api)
    hub.include_router(audit_proxy.router)
    seen = []

    async def resolve(request):
        return "http://audit-fixture", 5.0, None

    async def capture(request):
        seen.append((request.method, request.url.path, dict(request.url.params), request.headers.get("authorization")))

    async def proxy_client(request, *, base_url, timeout):
        assert request.state.user.username == "fixture-admin"
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=native), base_url=base_url,
            event_hooks={"request": [capture]},
        )

    monkeypatch.setattr(audit_proxy, "_resolve_audit_service_url", resolve)
    monkeypatch.setattr(audit_proxy, "_get_proxy_client", proxy_client)
    return repository, seen


def test_audit_time_validation_encoding_limits_and_closed_contract():
    method, path, body = business.request_parts("local_audit_events", {
        "from": "2026-11-14T15:00:00+08:00", "to": "2026-11-14T16:00:00+08:00",
        "strategy_id": "strategy&other=1", "correlation_id": "corr+trace",
    })
    assert method == "GET" and urlsplit(path).path == "/audit/events" and body is None
    query = parse_qs(urlsplit(path).query)
    assert query["strategy_id"] == ["strategy&other=1"]
    assert query["correlation_id"] == ["corr+trace"] and query["limit"] == ["100"]
    for args in [
        {"from": "bad"}, {"from": "2026-11-14T08:00:00"},
        {"from": "2026-11-14T09:00:00Z", "to": "2026-11-14T08:00:00Z"},
        {"from": "2026-11-14"}, {"limit": 101}, {"limit": 0}, {"account": "other"},
        {"path": "/audit/issues/resolve-all"},
    ]:
        with pytest.raises((ValueError, jsonschema.ValidationError)):
            business.request_parts("local_audit_events", args)


def test_events_and_compact_groups_reuse_native_filters(client, hub, audit):
    repository, seen = audit
    asyncio.run(repository.ingest([
        event("signal", stage="strategy", level="info"),
        event("risk", stage="risk", level="info", upstream="signal"),
        event("order-1", upstream="risk"), event("order-2", time="2026-11-14T08:01:00Z"),
        event("other-strategy", strategy="strategy-2"),
        event("other-correlation", correlation="corr-2"),
        event("outside-window", time="2026-11-13T08:00:00Z"),
        event("market", stage="market_data"),
    ]))
    _, tokens = delegated(client)
    filters = {"from": "2026-11-14T15:00:00+08:00", "to": "2026-11-14T17:00:00+08:00", "strategy_id": "strategy-1", "correlation_id": "corr-1"}
    events = result(rpc(client, tokens, "local_audit_events", filters))
    assert [item["event_id"] for item in events["items"]] == ["signal", "risk", "order-1", "market", "order-2"]
    trace = result(rpc(client, tokens, "local_audit_events", {"event_id": "risk"}))
    assert {item["event_id"] for item in trace["items"]} == {"signal", "risk", "order-1"}
    groups = result(rpc(client, tokens, "local_audit_issues", {**filters, "limit": 1}))
    assert groups["total"] == 2 and groups["total_issues"] == 3
    group = groups["items"][0]
    assert group["count"] == group["open_count"] == 2
    assert group["latest"]["event_id"] == "order-2"
    assert "members" not in group and "items" not in group
    page = result(rpc(client, tokens, "local_audit_issues", {**filters, "offset": 1, "limit": 1}))
    assert page["items"][0]["latest"]["stage"] == "market_data"
    exact = result(rpc(client, tokens, "local_audit_issues", {**filters, "signature": group["signature"], "status": "open", "severity": "high", "stage": "order"}))
    assert exact["items"] == [group]
    names = {item["name"] for item in rpc(client, tokens, method="tools/list").json()["result"]["tools"]}
    assert {"local_audit_events", "local_audit_issues"} <= names
    assert "local_audit_resolve_group" not in names
    assert rpc(client, tokens, "local_audit_resolve_group", {}).status_code == 403
    assert all(method == "GET" and authorization.startswith("Bearer ") for method, _, _, authorization in seen)


def test_group_done_is_scoped_atomic_and_idempotent(client, hub, audit):
    repository, seen = audit
    asyncio.run(repository.ingest([event("one"), event("two"), event("unrelated", strategy="strategy-2")]))
    _, tokens = delegated(client, scopes=("local-runtime:connect", "local-runtime:read", "local-runtime:prepare"))
    filters = {"strategy_id": "strategy-1", "status": "open"}
    group = result(rpc(client, tokens, "local_audit_issues", filters))["items"][0]
    args = {**filters, "signature": group["signature"], "expected_group_hash": group["group_hash"], "idempotencyKey": "done-group-0001"}
    completed = result(rpc(client, tokens, "local_audit_resolve_group", args))
    assert completed["status"] == "completed"
    outcome = completed["result"]
    assert outcome["resolved_count"] == 2 and outcome["group"]["open_count"] == 0
    assert outcome["group"]["latest"]["status"] == "resolved"
    assert outcome["group"]["latest"]["resolved_at"]
    assert result(rpc(client, tokens, "local_audit_resolve_group", args)) == completed
    assert sum(method == "POST" for method, *_ in seen) == 1
    remaining = result(rpc(client, tokens, "local_audit_issues", {"status": "open"}))
    assert remaining["total_issues"] == 1 and remaining["items"][0]["latest"]["event_id"] == "unrelated"
    assert result(rpc(client, tokens, "local_runtime_command", {"id": completed["id"]})) == completed
    # A retry with another key cannot acknowledge a group that has changed.
    rejected = rpc(client, tokens, "local_audit_resolve_group", {**args, "idempotencyKey": "done-group-0002"}).json()["result"]
    assert rejected["isError"] and "AUDIT_GROUP_CHANGED" in rejected["content"][0]["text"]


def test_new_arrivals_refuse_group_done_and_native_denials_stay_authoritative(client, hub, audit, monkeypatch):
    repository, seen = audit
    asyncio.run(repository.ingest([event("old")]))
    _, tokens = delegated(client, scopes=("local-runtime:connect", "local-runtime:read", "local-runtime:prepare"))
    group = result(rpc(client, tokens, "local_audit_issues", {}))["items"][0]
    asyncio.run(repository.ingest([event("new")]))
    args = {"signature": group["signature"], "expected_group_hash": group["group_hash"], "idempotencyKey": "changed-group-01"}
    denied = rpc(client, tokens, "local_audit_resolve_group", args).json()["result"]
    assert denied["isError"] and "AUDIT_GROUP_CHANGED" in denied["content"][0]["text"]
    assert result(rpc(client, tokens, "local_audit_issues", {}))["items"][0]["open_count"] == 2

    def deny(*args, **kwargs):
        raise HTTPException(403, detail={"code": "NATIVE_AUDIT_DENIED"})

    monkeypatch.setattr(audit_proxy, "require_service_license", deny)
    before = len(seen)
    for name in ("local_audit_events", "local_audit_issues", "local_audit_resolve_group"):
        arguments = {**args, "idempotencyKey": "denied-group-01"} if name.endswith("resolve_group") else {}
        refused = rpc(client, tokens, name, arguments).json()["result"]
        assert refused["isError"] and "NATIVE_AUDIT_DENIED" in refused["content"][0]["text"]
    assert len(seen) == before
