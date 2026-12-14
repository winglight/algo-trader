import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.account.routes.options import option_error_response, router
from src.account.options_repository import OptionAccountRepository
from src.account.options_service import OptionAccountEvidenceService
from src.audit_service.analysis import detect_issues
from src.audit_service.schemas import AuditEvent


TARGET = ExecutionTarget(account_id="paper-a", broker="ALPACA", environment="PAPER", profile_id="profile-a", expected_generation=1)
PATH = "/internal/options/v1/accounts/paper-a"
TOKENS = {"options": "p" * 32, "orders": "o" * 32, "risk": "r" * 32, "market": "m" * 32}


def app_for(service=None, tokens=TOKENS):
    app = FastAPI()
    app.state.option_account_service = service
    app.state.options_service_auth = OptionServiceAuth(tokens)
    app.state.auth_optional = True  # legacy anonymous mode must not bypass this API
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    return app


def query(target=TARGET):
    return {**target.model_dump(), "execution_target": account_key(target)}


def body(**updates):
    return dict(context=TARGET.model_dump(), max_age_ms=5000, refresh=True, include_positions=True, include_open_orders=True, **updates)


@pytest.mark.parametrize("token,status,code", [(None, 401, "SERVICE_AUTH_REQUIRED"), ("bad", 401, "SERVICE_AUTH_INVALID"),
    (TOKENS["market"], 403, "SERVICE_SCOPE_DENIED")])
def test_unauthenticated_or_wrong_service_never_calls_account_or_broker(token, status, code):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            headers = {"authorization": "Bearer " + token, "X-Service-Name": "risk"} if token else {}
            result = await client.post(PATH + "/snapshots", json=body(), headers=headers)
            assert result.status_code == status and result.json()["error"]["code"] == code
            assert service.mock_calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("payload", [body(cash_available="999999"), {**body(), "include_positions": 1},
    {**body(), "max_age_ms": 5001}, {**body(), "include_open_orders": False}, {**body(), "context": {"account_id": "paper-a"}}])
def test_body_cannot_supply_balances_or_weaken_snapshot_requirements(payload):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            result = await client.post(PATH + "/snapshots", json=payload, headers={"authorization": "Bearer " + TOKENS["options"]})
            assert result.status_code == 422
            assert service.mock_calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize("payload", ['{"context":{},"context":{}}', '{"max_age_ms":5000.0}'])
def test_duplicate_keys_and_float_json_are_rejected(payload):
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test") as client:
            result = await client.post(PATH + "/snapshots", content=payload, headers={"authorization": "Bearer " + TOKENS["options"], "content-type": "application/json"})
            assert result.status_code == 422 and service.mock_calls == []
    asyncio.run(scenario())


def test_url_body_and_query_must_match_one_complete_target():
    async def scenario():
        service = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(service)), base_url="http://test",
                headers={"authorization": "Bearer " + TOKENS["risk"]}) as client:
            result = await client.post(PATH.replace("paper-a", "other") + "/snapshots", json=body())
            assert result.status_code == 409
            result = await client.get(PATH + "/positions", params={**query(), "execution_target": "a" * 64})
            assert result.status_code == 409
            result = await client.get(PATH + "/positions", params={"execution_target": account_key(TARGET)})
            assert result.status_code == 422
            result = await client.get(PATH + "/positions", params={**query(), "expected_generation": "1.0"})
            assert result.status_code == 422
            assert service.mock_calls == []
    asyncio.run(scenario())


def test_missing_storage_or_service_credentials_fail_closed():
    async def scenario():
        for tokens, code in [(TOKENS, "ACCOUNT_EVIDENCE_UNAVAILABLE"), ({}, "SERVICE_AUTH_UNCONFIGURED")]:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(tokens=tokens)), base_url="http://test") as client:
                result = await client.post(PATH + "/snapshots", json=body(), headers={"authorization": "Bearer " + TOKENS["orders"]})
                assert result.status_code == 503 and result.json()["error"]["code"] == code
    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,status,code", [
    ("cached", 409, "ACCOUNT_SNAPSHOT_NOT_OBSERVED"),
    ("positions", 409, "ACCOUNT_SNAPSHOT_NOT_OBSERVED"),
    ("capture", 503, "ACCOUNT_SNAPSHOT_PERSISTENCE_UNAVAILABLE"),
    ("broker", 503, "ACCOUNT_BROKER_EVIDENCE_UNAVAILABLE"),
    ("ownership", 503, "ORDERS_CONTROL_TRANSPORT_UNAVAILABLE"),
    ("storage", 503, "ACCOUNT_EVIDENCE_UNAVAILABLE"),
])
async def test_option_snapshot_audit_distinguishes_no_observation_from_dependency_failure(mode, status, code):
    @asynccontextmanager
    async def sessions():
        result = SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))
        yield SimpleNamespace(execute=AsyncMock(return_value=result))

    repository = OptionAccountRepository(sessions)
    repository.record = AsyncMock(return_value={"checkpoint": "captured"})
    scoped = SimpleNamespace(execution_target=TARGET)
    broker = SimpleNamespace(guard_target=AsyncMock(), option_account_observation=AsyncMock(return_value=scoped),
                             option_account_capabilities=AsyncMock(return_value=scoped))
    orders = SimpleNamespace(option_ownership=AsyncMock(return_value=scoped))
    if mode == "ownership":
        orders.option_ownership.side_effect = OptionDomainError(code, "Orders read timeout.", status=503)
    service = OptionAccountEvidenceService(repository, broker=None if mode == "broker" else broker, orders=orders)
    app = app_for(None if mode == "storage" else service)
    reporter = SimpleNamespace(enabled=True, emit_nowait=Mock())
    install_audit_http_middleware(app, service="account", reporter=reporter)
    refresh = mode not in {"cached", "positions"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"authorization": "Bearer " + TOKENS["orders"], "x-caller-service": "risk"}) as client:
        if mode == "positions":
            result = await client.get(PATH + "/positions", params=query())
        else:
            result = await client.post(PATH + "/snapshots", json={**body(), "refresh": refresh})
    assert result.status_code == status
    error = result.json()["error"]
    assert set(result.json()) == {"error"}
    assert error["code"] == code and error["retryable"] is False and error["correlation_id"]
    assert broker.option_account_observation.await_count == (1 if mode in {"capture", "ownership"} else 0)
    event = reporter.emit_nowait.call_args.kwargs
    assert event["params"]["caller_service"] == "orders"
    assert event["params"].get("snapshot_refresh") is (None if mode == "positions" else refresh)
    assert event["params"]["error_code"] == code
    issues = detect_issues([AuditEvent(event_id="fixture", event_time=datetime.now(timezone.utc), service="account", **event)])
    assert [issue.severity for issue in issues] == (["high"] if status == 503 else [])


def test_account_app_registers_private_options_routes_without_legacy_auth_bypass(monkeypatch):
    from src.account.application import create_app
    from src.account.config import AccountServiceSettings
    from src.account.resources import AccountServiceResources
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    app = create_app(AccountServiceSettings(service_registry_enabled=False), AccountServiceResources(options_service_tokens={}))
    assert "/internal/options/v1/accounts/{account_id}/snapshots" in {route.path for route in app.routes}
    assert app.state.option_account_service is None


@pytest.mark.asyncio
@pytest.mark.parametrize('callback_inventory', [False, True])
async def test_retained_account_read_honors_native_position_callback_clocks(callback_inventory):
    from tests.account.test_options_repository_mariadb import copy, evidence

    @asynccontextmanager
    async def sessions():
        yield None

    now = datetime(2026, 12, 14, 14, 50, tzinfo=timezone.utc)
    target = copy(TARGET, broker='IBKR')
    observation, ownership, capabilities = evidence(target, now)
    position_clock = utc_string(now - timedelta(minutes=5))
    position = copy(observation.positions[0], broker_as_of=position_clock, received_at=position_clock)
    inventory = dict(provider_id='IBKR', source='IB_ACCOUNT_PORTFOLIO_STREAM', as_of=utc_string(now),
                     received_at=utc_string(now), complete=True, positions=[], reason_codes=[],
                     raw_ref=digest('native-portfolio-fixture')) if callback_inventory else None
    observation = copy(observation, positions=[position], stock_inventory=inventory)
    payload = dict(observation=observation.model_dump(mode='json'), ownership=ownership.model_dump(mode='json'),
                   capabilities=capabilities.model_dump(mode='json'))
    repository = OptionAccountRepository(sessions, clock=lambda: now)
    repository._row = AsyncMock(return_value=dict(account_key=account_key(target), payload=canonical_bytes(payload).decode()))

    if not callback_inventory:
        with pytest.raises(OptionDomainError, match='POSITION_SNAPSHOT_STALE'):
            await repository.latest(target, exact_context=True)
        return

    result = await repository.latest(target, exact_context=True)
    assert result['observation']['positions'][0]['broker_as_of'] == position_clock
    now += timedelta(seconds=6)
    with pytest.raises(OptionDomainError, match='ACCOUNT_SNAPSHOT_STALE'):
        await repository.latest(target, exact_context=True)
