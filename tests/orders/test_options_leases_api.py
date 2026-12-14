"""Lease permissions, strict HTTP contracts and Orders application wiring."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_control import WriterLease, WriterLeaseClaim, WriterLeaseRenew
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_lease_service import OptionWriterLeaseService, RunnerOptionContextGuard
from src.orders.routes.options_leases import router

TARGET = ExecutionTarget(account_id="account", broker="ALPACA", environment="PAPER", profile_id="profile", expected_generation=1)
CLAIM = WriterLeaseClaim(context=TARGET, guardian_instance_id="guardian", command_id="command")
RECEIPT = WriterLease(execution_target=TARGET, protection_session_id="session", guardian_instance_id="guardian", guardian_epoch=1,
                     expires_at="2026-10-05T14:00:15Z", resource_version=1)
PREFIX = "/internal/options/v1/order-groups/protection-leases/session"
TOKENS = {"risk": "r" * 32, "options": "o" * 32, "account": "a" * 32, "orders": "d" * 32, "market": "m" * 32}


def make_app():
    repository = SimpleNamespace(claim=AsyncMock(return_value=RECEIPT), renew=AsyncMock(return_value=RECEIPT), get=AsyncMock(return_value=RECEIPT))
    guard = SimpleNamespace(guard=AsyncMock())
    app = FastAPI()
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.state.options_service_auth = OptionServiceAuth(TOKENS)
    app.state.option_writer_service = OptionWriterLeaseService(repository, guard)
    app.include_router(router)
    return app, repository, guard


def test_only_risk_can_mutate_lease_even_when_caller_supplies_guardian_label():
    async def scenario():
        app, repo, guard = make_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
            for operation in ("claim", "renew"):
                for actor in (None, "options", "account", "orders", "market", "unknown"):
                    headers = {"X-Role": "risk", "X-Service": "risk"}
                    if actor: headers["Authorization"] = "Bearer " + TOKENS.get(actor, "x" * 32)
                    response = await client.post(PREFIX + "/" + operation, content=canonical_bytes(CLAIM.model_dump(mode="json")), headers=headers)
                    assert response.status_code == (401 if actor in (None, "unknown") else 403)
            repo.claim.assert_not_awaited()
            repo.renew.assert_not_awaited()
            guard.guard.assert_not_awaited()
            response = await client.post(PREFIX + "/claim", content=canonical_bytes(CLAIM.model_dump(mode="json")), headers={"Authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 200 and response.json() == RECEIPT.model_dump(mode="json")
            assert guard.guard.await_count == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["missing-context", "float-generation", "bool-epoch", "unknown-authority", "duplicate-key", "malformed-json"])
def test_strict_lease_requests_cannot_choose_defaults_or_authorization(case):
    async def scenario():
        app, repo, guard = make_app()
        body = CLAIM.model_dump(mode="json")
        if case == "missing-context": del body["context"]["account_id"]
        if case == "float-generation": body["context"]["expected_generation"] = 1.0
        if case == "bool-epoch": body["expected_epoch"] = True
        if case == "unknown-authority": body["guardian_epoch"] = 999
        if case == "float-generation":
            raw = b'{"context":{"account_id":"account","broker":"ALPACA","environment":"PAPER","profile_id":"profile","expected_generation":1.0},"guardian_instance_id":"guardian","command_id":"command"}'
        elif case == "duplicate-key": raw = b'{"command_id":"one","command_id":"two"}'
        elif case == "malformed-json": raw = b'{'
        else: raw = canonical_bytes(body)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
            response = await client.post(PREFIX + "/claim", content=raw, headers={"Authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 422
            repo.claim.assert_not_awaited()
            guard.guard.assert_not_awaited()
    asyncio.run(scenario())


def test_read_requires_explicit_scope_and_only_options_or_risk_can_query():
    async def scenario():
        app, repo, guard = make_app()
        query = {**TARGET.model_dump(mode="json"), "execution_target": account_key(TARGET)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
            for actor in ("options", "risk", "account", "market", "orders"):
                response = await client.get(PREFIX, params=query, headers={"Authorization": "Bearer " + TOKENS[actor]})
                assert response.status_code == (200 if actor in ("options", "risk") else 403)
            response = await client.get(PREFIX, params={**query, "execution_target": "a" * 64}, headers={"Authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 409
            for field in query:
                response = await client.get(PREFIX, params={key: value for key, value in query.items() if key != field}, headers={"Authorization": "Bearer " + TOKENS["risk"]})
                assert response.status_code == 422
            assert repo.get.await_count == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["auth", "storage", "runner"])
def test_missing_dependencies_never_enable_unguarded_claims(missing):
    async def scenario():
        app, repo, guard = make_app()
        if missing == "auth": app.state.options_service_auth = OptionServiceAuth({})
        if missing == "storage": app.state.option_writer_service = None
        if missing == "runner": app.state.option_writer_service.guard = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
            response = await client.post(PREFIX + "/claim", content=canonical_bytes(CLAIM.model_dump(mode="json")), headers={"Authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 503
            repo.claim.assert_not_awaited()
    asyncio.run(scenario())


def test_connection_change_after_commit_rejects_receipt_and_keeps_command_identity_for_recovery():
    async def scenario():
        app, repo, guard = make_app()
        guard.guard.side_effect = [None, OptionDomainError("CONNECTION_FENCED", "Fixture changed", status=409)]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
            response = await client.post(PREFIX + "/claim", content=canonical_bytes(CLAIM.model_dump(mode="json")), headers={"Authorization": "Bearer " + TOKENS["risk"]})
            assert response.status_code == 409
            repo.claim.assert_awaited_once_with("session", CLAIM)
    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_existing_writer_control_uses_orders_fence_during_runner_timeout():
    app, repo, guard = make_app()
    guard.guard.side_effect = OptionDomainError('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE', 'Runner timed out', status=503)
    repo.emergency_status = AsyncMock(return_value=None)
    repo.claim.return_value = RECEIPT.model_copy(update={'guardian_epoch': 2})
    reclaim = CLAIM.model_copy(update={'expected_epoch': 1, 'command_id': 'recover'})
    renew = WriterLeaseRenew(context=TARGET, guardian_instance_id='guardian', guardian_epoch=1, command_id='renew')
    headers = {'Authorization': 'Bearer ' + TOKENS['risk']}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://orders') as client:
        status = await client.post(PREFIX + '/emergency-status', json={'context': TARGET.model_dump()}, headers=headers)
        assert status.status_code == 200 and status.json() is None
        restored = await client.post(PREFIX + '/claim', json=reclaim.model_dump(), headers=headers)
        assert restored.status_code == 200 and restored.json()['guardian_epoch'] == 2
        assert (await client.post(PREFIX + '/renew', json=renew.model_dump(), headers=headers)).status_code == 200
        guard.guard.assert_not_awaited()
        repo.emergency_status.assert_awaited_once_with(TARGET, 'session')
        repo.claim.assert_awaited_once_with('session', reclaim)
        repo.renew.assert_awaited_once_with('session', renew)


def test_runner_guard_converts_exact_scope_and_has_no_default_account():
    async def scenario():
        client = SimpleNamespace(guard_option_context=AsyncMock())
        await RunnerOptionContextGuard(client).guard(TARGET)
        request = client.guard_option_context.call_args.args[0]
        assert (request.protocol_version, request.execution_target, request.profile_id, request.account, request.environment, request.expected_generation) == (
            "options/1.0", account_key(TARGET), "profile", "account", "paper", 1)
    asyncio.run(scenario())


def test_application_wires_a_lazy_scoped_runner_client_only_for_explicit_orders_identity(monkeypatch):
    from src.orders import application
    from src.orders.resources import OrdersServiceResources
    from src.orders.config import OrdersServiceSettings
    monkeypatch.setenv("ORDERS_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    monkeypatch.setattr(application, "_auto_configure_redis_manager", lambda *args: None)
    calls = []
    remote = SimpleNamespace(close=AsyncMock())
    guard_remote = SimpleNamespace(close=AsyncMock())
    def factory(env, redis, *, options_service_token=None):
        calls.append(options_service_token)
        return iter((remote, guard_remote)).__next__
    monkeypatch.setattr(application, "_build_broker_runner_client_factory", factory)
    resources = OrdersServiceResources(options_service_tokens=TOKENS, option_writer_repository=SimpleNamespace(),
        option_group_repository=SimpleNamespace(sessions=None))
    app = application.create_app(OrdersServiceSettings(service_registry_enabled=False), resources)
    assert isinstance(app.state.option_writer_service.guard, RunnerOptionContextGuard)
    assert resources.option_context_guard.client is guard_remote and calls == [TOKENS["orders"]]
    assert app.state.option_group_service.runner is remote
    assert app.state.option_group_service.risk._timeout == 30
    paths = app.openapi()["paths"]
    assert PREFIX.replace("session", "{session_id}") + "/claim" in paths
    blank = OrdersServiceResources(options_service_tokens={"risk": TOKENS["risk"]})
    application.create_app(OrdersServiceSettings(service_registry_enabled=False), blank)
    assert blank.option_context_guard is None and calls == [TOKENS["orders"]]
    injected = SimpleNamespace(guard=AsyncMock())
    application.create_app(OrdersServiceSettings(service_registry_enabled=False), OrdersServiceResources(options_service_tokens=TOKENS, option_context_guard=injected))
    assert calls == [TOKENS["orders"]]


@pytest.mark.asyncio
async def test_overdue_runner_guard_refuses_before_persisting_a_writer_claim(monkeypatch):
    from src.orders import options_lease_service

    monkeypatch.setattr(options_lease_service, 'CONTEXT_GUARD_TIMEOUT_SECONDS', .02)
    canceled = asyncio.Event()

    async def stalled():
        try:
            await asyncio.Future()
        finally:
            canceled.set()

    client = SimpleNamespace(current_option_context=AsyncMock(side_effect=stalled))
    repository = SimpleNamespace(claim=AsyncMock())
    service = OptionWriterLeaseService(repository, RunnerOptionContextGuard(client))
    with pytest.raises(OptionDomainError, match='BROKER_OPTIONS_TRANSPORT_UNAVAILABLE') as failure:
        await asyncio.wait_for(service.claim('session', CLAIM), .25)
    assert failure.value.status == 503 and canceled.is_set()
    client.current_option_context.assert_awaited_once()
    repository.claim.assert_not_awaited()
