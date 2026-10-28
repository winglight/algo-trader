"""BUG450: cold-account diagnostics are read-only, never admission authority."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import timedelta
import json

from fastapi import FastAPI
import httpx
import pytest

from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.risk_service.exposure_service import ExposureService
from src.risk_service.routes.exposure import activation_router
from tests.risk_service.test_account_limits_decoupled import MemoryDB, NOW, TARGET
from tests.risk_service.test_settings_backed_admission import Repository


def setup(*, missing_clients=False):
    db = MemoryDB()
    repo = Repository(db.sessions, clock=lambda: NOW)
    account = SimpleNamespace(snapshot=AsyncMock())
    orders = SimpleNamespace(admission_readiness=AsyncMock())
    runner = SimpleNamespace(admission_fence=AsyncMock())
    exposure = ExposureService(repo, account=None if missing_clients else account, certified_sources={})
    activation = AccountAdmissionActivation(exposure, policies=AccountAdmissionPolicies(),
        orders=None if missing_clients else orders, runner=None if missing_clients else runner)
    app = FastAPI()
    app.state.options_service_auth = OptionServiceAuth({'options': 'synthetic-options-service-token-123456'})
    app.state.exposure_service = exposure
    app.state.account_admission_activation = activation
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(activation_router)
    return db, repo, activation, app, (account.snapshot, orders.admission_readiness, runner.admission_fence)


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_clients', [False, True])
async def test_sdk_reads_empty_limits_and_blocked_readiness_without_creating_budget(missing_clients):
    db, repo, activation, app, remote_calls = setup(missing_clients=missing_clients)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://synthetic-risk') as http:
        sdk = OptionEntryClient('http://synthetic-risk', service_token='synthetic-options-service-token-123456', client=http)
        for target in (TARGET, TARGET.model_copy(update={'account_id': 'another-synthetic-account'}), TARGET):
            limits = await sdk.account_limits(target)
            assert not limits.configured and not limits.budget_available
            state = await sdk.account_readiness(target)
            assert state.context == target and state.retained_context is None
            assert state.execution_authority is False
            assert {'ACCOUNT_ADMISSION_UNAVAILABLE', 'ACCOUNT_RISK_SETTINGS_REQUIRED'} <= set(state.reason_codes)
            assert state.policy_id is state.policy_expires_at is None
            if missing_clients:
                assert {'ADMISSION_CLIENT_ACCOUNT_UNAVAILABLE', 'ADMISSION_CLIENT_ORDERS_UNAVAILABLE',
                        'ADMISSION_CLIENT_RUNNER_UNAVAILABLE'} <= set(state.reason_codes)
    assert not db.budgets and not db.limits and not db.receipts and not db.events and not db.signals
    for call in remote_calls:
        call.assert_not_awaited()
    # The financial command guard is unchanged; only the diagnostic handles absence.
    async with repo.sessions() as session:
        with pytest.raises(OptionDomainError, match='ACCOUNT_ADMISSION_UNAVAILABLE'):
            await repo._lock(session, activation.exposure.scope(TARGET).key)


@pytest.mark.asyncio
async def test_configured_policy_without_budget_is_not_retained_admission():
    db, _, activation, _, remote_calls = setup()
    activation.policies = AccountAdmissionPolicies(json.dumps([{
        'account': activation.exposure.scope(TARGET).model_dump(mode='json'),
        'policy_id': 'synthetic-policy', 'revision': 1, 'source_ref': 'synthetic-authority',
        'baseline_open_risk_cash': '0', 'max_open_risk_cash': '100', 'bp_limit_cash': '100',
        'as_of': utc_string(NOW-timedelta(minutes=1)), 'expires_at': utc_string(NOW+timedelta(hours=1)),
    }]))
    state = await activation.readiness(TARGET)
    assert state.reason_codes == ['ACCOUNT_ADMISSION_UNAVAILABLE']
    assert state.execution_authority is False and state.retained_context is None
    assert state.policy_id is state.policy_expires_at is None
    assert not db.budgets and not db.limits and not db.receipts and not db.events
    for call in remote_calls:
        call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [OptionDomainError('ADMISSION_EVIDENCE_INVALID', 'synthetic corrupt evidence'),
                                  RuntimeError('synthetic storage failure')])
async def test_readiness_does_not_hide_other_storage_or_evidence_errors(failure):
    db, repo, activation, _, _ = setup()
    repo._lock = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure), match=str(failure)):
        await activation.readiness(TARGET)
    assert not db.budgets and not db.receipts
