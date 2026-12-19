import pytest
from fastapi.testclient import TestClient

from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth


def test_runner_registers_options_routes_but_cannot_bypass_unconfigured_registry(monkeypatch):
    monkeypatch.delenv("ATI_OPTIONS_SERVICE_TOKENS", raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    # No lifespan: no broker connections or external services in this check.
    client = TestClient(app)
    assert any(route.path == "/broker/options/v1/context" for route in app.routes)
    response = client.post("/broker/options/v1/context", json={})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_AUTH_UNCONFIGURED"


def test_retired_trade_result_routes_reject_without_a_broker_connection(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.delenv("ATI_OPTIONS_SERVICE_TOKENS", raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    tokens = {"account": "a" * 48, "orders": "d" * 48, "market": "m" * 48}
    app.state.options_service_auth = OptionServiceAuth(tokens)
    guard = AsyncMock(side_effect=AssertionError("Retired routes cannot reach a broker connection"))
    app.state.option_context = SimpleNamespace(guard=guard, current_account=guard)
    client = TestClient(app)

    for route, code in {
        "activities/backfill": "OPTION_ACTIVITY_BACKFILL_RETIRED",
        "activities/interpret": "OPTION_ACTIVITY_INTERPRET_RETIRED",
        "reconciliation": "BROKER_RECONCILIATION_RETIRED",
    }.items():
        path = f"/broker/options/v1/{route}"
        assert client.post(path).status_code == 401
        assert client.post(path, headers={"Authorization": f"Bearer {tokens['market']}"}).status_code == 403
        for principal in ("account", "orders"):
            response = client.post(path, content=b"invalid JSON",
                                   headers={"Authorization": f"Bearer {tokens[principal]}"})
            assert response.status_code == 410
            assert response.json()["error"]["code"] == code
    guard.assert_not_awaited()


def test_options_service_can_read_current_context_without_broker_data_or_dispatch_access(monkeypatch):
    from types import SimpleNamespace
    from ati_shared_sdk.common.options.models import ExecutionTarget

    monkeypatch.delenv("ATI_OPTIONS_SERVICE_TOKENS", raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    app.state.options_service_auth = OptionServiceAuth({"options": "o" * 48, "risk": "r" * 48, "account": "a" * 48, "market": "m" * 48})
    target = ExecutionTarget(broker="IBKR", environment="PAPER", account_id="paper-account",
        profile_id="ibkr_paper", expected_generation=1)

    async def current_target():
        return target

    app.state.option_context = SimpleNamespace(current_target=current_target)
    client = TestClient(app)
    headers = {"Authorization": "Bearer " + "o" * 48}
    response = client.post("/broker/options/v1/context/current", json={}, headers=headers)
    assert response.status_code == 200
    assert response.json() == target.model_dump(mode="json")
    account = client.post('/broker/options/v1/context/current',json={},headers={'Authorization':'Bearer '+'a'*48})
    assert account.status_code==200 and account.json()==target.model_dump(mode='json')
    market_headers = {'Authorization': 'Bearer ' + 'm' * 48}
    market = client.post('/broker/options/v1/context/current', json={}, headers=market_headers)
    assert market.status_code == 200 and market.json() == target.model_dump(mode='json')
    assert client.post('/broker/options/v1/context/current', json={'profile_id':'other'}, headers=market_headers).status_code == 422
    assert client.post('/broker/options/v1/orders/preview', json={}, headers=market_headers).status_code == 403
    assert client.post('/broker/options/v1/context/current',json={'profile_id':'other'},
        headers={'Authorization':'Bearer '+'a'*48}).status_code==422
    assert client.post('/broker/options/v1/execution/submit',json={},
        headers={'Authorization':'Bearer '+'a'*48}).status_code!=200
    denied = client.post("/broker/options/v1/context/current", json={}, headers={"Authorization": "Bearer " + "r" * 48})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "SERVICE_SCOPE_DENIED"
    assert client.post("/broker/options/v1/contracts/query", json={}, headers=headers).status_code == 403


def test_retained_journal_read_does_not_require_a_live_execution_connection(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.options.broker_journal import JournalPage
    from ati_shared_sdk.common.options.models import ExecutionTarget

    monkeypatch.delenv('ATI_OPTIONS_SERVICE_TOKENS', raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    app.state.options_service_auth = OptionServiceAuth({'orders': 'd' * 48, 'options': 'o' * 48})
    guard = AsyncMock(side_effect=AssertionError('Retained journal must not consult current broker connection'))
    app.state.option_context = SimpleNamespace(guard=guard, active_adapter=lambda: None)
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper-account',
        profile_id='ibkr_paper', expected_generation=11)
    page = JournalPage(context=target, after_sequence=9, head_sequence=9, next_sequence=9, has_more=False, events=[])
    app.state.option_journal = SimpleNamespace(page=AsyncMock(return_value=page))
    client = TestClient(app)
    query = dict(context=target.model_dump(mode='json'), after_sequence=9, limit=1)
    response = client.post('/broker/options/v1/events/query', json=query,
        headers={'Authorization': 'Bearer ' + 'd' * 48})
    assert response.status_code == 200
    assert response.json() == page.model_dump(mode='json')
    guard.assert_not_awaited()
    assert client.post('/broker/options/v1/events/query', json=query,
        headers={'Authorization': 'Bearer ' + 'o' * 48}).status_code == 403


def test_option_account_display_reads_bound_broker_and_returns_structured_errors(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from algo_trader_broker_sdk import dataclass_to_payload
    from ati_shared_sdk.common.options.canonical import strict_json_loads
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from src.broker_runner.options_context import RunnerOptionContext

    monkeypatch.delenv('ATI_OPTIONS_SERVICE_TOKENS', raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    app.state.options_service_auth = OptionServiceAuth({'options': 'o' * 48})
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper-account',
                             profile_id='ibkr_paper', expected_generation=1)
    scope = RunnerOptionContext.scope(target)
    data = dict(positions=[], open_orders=[], equity_cash='500')
    adapter = SimpleNamespace(option_account_display=AsyncMock(return_value=data), bind_option_account=Mock())
    binding = object()
    app.state.option_context = SimpleNamespace(current_account=AsyncMock(return_value=(adapter, binding)),
                                               guard=AsyncMock(return_value=(adapter, binding)))
    client = TestClient(app, headers={'Authorization': 'Bearer ' + 'o' * 48})
    response = client.post('/broker/options/v1/account/display', json=dataclass_to_payload(scope))
    assert response.status_code == 200 and strict_json_loads(response.content)['observation'] == data
    adapter.option_account_display.assert_awaited_once_with(scope)
    adapter.bind_option_account.assert_called_once_with(binding)

    del adapter.option_account_display
    refusal = client.post('/broker/options/v1/account/display', json=dataclass_to_payload(scope))
    assert refusal.status_code == 503 and refusal.json()['error']['code'] == 'ACCOUNT_DISPLAY_UNAVAILABLE'


@pytest.mark.parametrize('permissions', [False, True])
@pytest.mark.parametrize('change', [None, 'connection', 'scope', 'malformed'])
def test_option_capability_routes_verify_exact_scope_once_on_either_side(monkeypatch, permissions, change):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import Mock

    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options_account import OptionAccountPermissions
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from src.broker_runner.options_context import RunnerOptionContext
    from tests.broker_runner.test_options_certification import native

    monkeypatch.delenv('ATI_OPTIONS_SERVICE_TOKENS', raising=False)
    app = create_app(BrokerRunnerSettings(profile_registry_enabled=False, service_registry_enabled=False))
    app.state.options_service_auth = OptionServiceAuth({'account': 'a' * 48, 'orders': 'd' * 48})
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper-account',
                             profile_id='ibkr_paper', expected_generation=1)
    scope = RunnerOptionContext.scope(target)
    caps = native(scope, broker='IBKR')
    result = OptionAccountPermissions(scope, 'UNKNOWN', None, (), 'UNKNOWN', 'UNKNOWN', 'UNKNOWN',
        'UNKNOWN', caps.observed_at, caps.expires_at, 'native-read', ()) if permissions else caps
    if change == 'scope':
        result = replace(result, scope=replace(scope, expected_generation=2))
    elif change == 'malformed':
        result = {}
    calls = []
    adapter = SimpleNamespace(adapter_id='ibkr_paper', manifest=lambda: SimpleNamespace(provider_id='IBKR'),
                              bind_option_account=Mock())

    async def verify(request):
        assert request == scope
        calls.append('guard')
        if change == 'connection' and calls.count('guard') > 1:
            raise OptionDomainError('CONNECTION_FENCED', 'Test connection retired.')
        return adapter, 'DU_SYNTHETIC'

    async def read(request):
        assert request == scope
        calls.append('native')
        return result

    if permissions:
        path, token = '/account/permissions', 'a'
        adapter.option_account_permissions = read
    else:
        path, token = '/capabilities', 'd'
        adapter.option_capabilities = read
    context = object.__new__(RunnerOptionContext)
    context._bound = (object(), target, 'DU_SYNTHETIC')
    context.guard = verify
    app.state.option_context = context
    url = '/broker/options/v1' + path
    request = dataclass_to_payload(scope)
    client = TestClient(app)
    if permissions:
        assert client.post(url, json=request, headers={'Authorization': 'Bearer ' + 'd' * 48}).status_code == 403
        assert not calls
    response = client.post(url, json=request, headers={'Authorization': 'Bearer ' + token * 48})
    assert calls == ['guard', 'native', 'guard']
    adapter.bind_option_account.assert_called_once()
    assert adapter.bind_option_account.call_args.args[0].scope == scope
    if change:
        expected = {'connection': 'CONNECTION_FENCED', 'scope': 'BROKER_OPTIONS_RESPONSE_INVALID',
                    'malformed': 'BROKER_OPTIONS_CONTRACT_INVALID'}
        assert response.json()['error']['code'] == expected[change]
    else:
        assert response.status_code == 200 and response.json() == dataclass_to_payload(result)
