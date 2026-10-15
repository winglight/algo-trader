import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
import httpx

from src.broker_runner.fund_collector import InactiveProfileFundCollector
from src.broker_runner.account_models import ManagementMode
from src.broker_runner.account_service import BrokerAccountProfileService, BrokerAccountManagementError
from src.broker_runner.account_security import BrokerCredentialCipher
from src.broker_runner.account_routes import router
from tests.broker_runner.test_database_account_profiles import _snapshot
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_inactive_funds_block_when_idle_and_scope_actual_profile_changes_without_self_feedback():
    active, inactive = N(profile_id='active'), N(profile_id='inactive')
    service = N(repository=N(list_profiles=AsyncMock(return_value=[active, inactive]),
        get_profile=AsyncMock(return_value=inactive)), collect_profile_funds=AsyncMock())
    worker = InactiveProfileFundCollector(service, active_profile_id='active')
    task = asyncio.create_task(worker.run())
    try:
        await until(lambda: service.collect_profile_funds.await_count == 1)
        service.collect_profile_funds.assert_awaited_once_with(inactive)
        for _ in range(20): await asyncio.sleep(0)
        service.repository.list_profiles.assert_awaited_once()
        worker.signals.notify('runner.options.context')
        worker.signals.notify('options.account', 'account')
        for _ in range(20): await asyncio.sleep(0)
        assert service.collect_profile_funds.await_count == 1
        worker.signals.notify('runner.profiles.changed', 'inactive')
        await until(lambda: service.collect_profile_funds.await_count == 2)
        service.repository.get_profile.assert_awaited_once_with('inactive')
        service.collect_profile_funds.side_effect = ConnectionError('native unavailable')
        worker.signals.notify('runner.profiles.changed', 'inactive')
        await until(lambda: service.collect_profile_funds.await_count == 3)
        for _ in range(20): await asyncio.sleep(0)
        assert service.collect_profile_funds.await_count == 3
    finally:
        worker.stop()
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [None, 'identity', 'profile'])
async def test_explicit_funds_refresh_keeps_original_source_times_and_rejects_changed_identity_or_profile(change):
    cipher = BrokerCredentialCipher(b'k'*32)
    profile = N(profile_id='inactive', id='id', enabled=True, management_mode=ManagementMode.API_MULTI_ACCOUNT,
        current_broker_account_id='bound', adapter_type='opaque-provider', config={}, config_fingerprint='original', revision=1)
    snapshot = _snapshot('2026-10-15T13:00:00+00:00', '1000', 1)
    repo = N(get_profile=AsyncMock(return_value=profile), get_encrypted_secrets=AsyncMock(return_value=None),
        account_view=AsyncMock(return_value={'broker_account_ref_hash':cipher.account_ref_hash(profile.adapter_type, snapshot.broker_account_ref)}),
        record_fund_snapshot=AsyncMock(), mark_fund_state_stale=AsyncMock())
    async def probe(*args):
        if change == 'profile':
            repo.get_profile.return_value = N(**{**vars(profile), 'revision':2})
        return snapshot
    service = BrokerAccountProfileService(repo, cipher, adapter_factory=N(probe=AsyncMock(side_effect=probe)))
    service.get_profile = AsyncMock(return_value={'profile_id':'inactive'})
    if change == 'identity':
        repo.account_view.return_value = {'broker_account_ref_hash':'other'}
    if change:
        with pytest.raises(BrokerAccountManagementError) as error:
            await service.refresh_funds('inactive')
        assert error.value.code == ('BROKER_ACCOUNT_IDENTITY_MISMATCH' if change=='identity' else 'BROKER_PROFILE_REVISION_CONFLICT')
        repo.record_fund_snapshot.assert_not_awaited()
        if change == 'profile': repo.mark_fund_state_stale.assert_not_awaited()
    else:
        assert await service.refresh_funds('inactive') == {'profile_id':'inactive'}
        repo.record_fund_snapshot.assert_awaited_once_with('bound', snapshot)
        assert snapshot.broker_observed_at == datetime(2026,10,15,13,tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_funds_refresh_is_a_distinct_post_and_equity_route_stays_readonly():
    app = FastAPI()
    app.state.broker_admin_api_token = 'isolated-test-token'
    app.state.broker_account_profile_service = N(refresh_funds=AsyncMock(return_value={'fund_state':{'equity':'1000'}}),
        equity=AsyncMock(return_value={'items':[]}))
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://runner',
        headers={'X-Broker-Admin-Token':'isolated-test-token'}) as client:
        response = await client.post('/broker/admin/profiles/inactive/fund-state/refresh')
        assert response.status_code == 200 and response.json()['fund_state']['equity'] == '1000'
        response = await client.get('/broker/admin/profiles/inactive/equity')
        assert response.status_code == 200 and response.json() == {'items':[]}
    app.state.broker_account_profile_service.refresh_funds.assert_awaited_once_with('inactive')
