from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from src.broker_runner.account_service import BrokerAccountProfileService, BrokerAccountManagementError
from src.broker_runner.account_security import account_ref_hash
from src.broker_runner.account_routes import router


class Repository:
    def __init__(self):
        self.profile=SimpleNamespace(id='profile-uuid',profile_id='ib',adapter_type='ibkr_paper',current_broker_account_id='paper',revision=3)
        self.accounts=[dict(id='paper',profile_id='profile-uuid',broker_account_ref='P',broker_account_masked='*P',status='active',environment='PAPER',environment_source='USER_CONFIRMED'),
                       dict(id='live',profile_id='profile-uuid',broker_account_ref='L',broker_account_masked='*L',status='disabled',environment='LIVE',environment_source='USER_CONFIRMED')]
        self.writes=[]
    async def get_profile(self,profile_id): return self.profile if profile_id=='ib' else None
    async def list_profile_accounts(self,profile_uuid): return self.accounts
    async def register_observed_account(self,**kwargs): self.writes.append(kwargs)
    async def account_view(self,account_id): return next((row for row in self.accounts if row['id']==account_id),None)
    async def record_fund_snapshot(self,account_id,snapshot): self.writes.append((account_id,snapshot)); return True


def app_for(repo, actual='L'):
    app=FastAPI(); app.state.broker_admin_api_token='fixture-admin'
    app.state.active_profile_id='ib'
    app.state.adapter=SimpleNamespace(get_account_summary=AsyncMock(return_value=[SimpleNamespace(account=actual)]))
    app.state.broker_account_profile_service=BrokerAccountProfileService(repo)
    app.include_router(router)
    return app


@pytest.mark.asyncio
async def test_group_observes_other_registered_account_without_selecting_it():
    repo=Repository(); app=app_for(repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture',headers={'X-Broker-Admin-Token':'fixture-admin'}) as client:
        response=await client.get('/broker/admin/profiles/ib/accounts')
        assert response.status_code==200
        group=response.json()
        assert group['execution_account_id']=='paper'
        assert group['observed']['account_id']=='live'
        assert group['observed']['environment']=='LIVE'
        assert group['accounts'][1]['status']=='disabled'
        assert 'broker_account_ref' not in group['accounts'][1]
        assert not repo.writes


@pytest.mark.asyncio
async def test_unavailable_gateway_does_not_hide_selectable_accounts():
    repo=Repository(); app=app_for(repo)
    app.state.adapter.get_account_summary.side_effect=RuntimeError('offline')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture',headers={'X-Broker-Admin-Token':'fixture-admin'}) as client:
        group=(await client.get('/broker/admin/profiles/ib/accounts')).json()
        assert group['observed']['status']=='UNAVAILABLE'
        assert len(group['accounts'])==2
        assert group['execution_account_id']=='paper'


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['no-confirm','stale-revision','stale-observation','unknown-environment'])
async def test_registration_rejects_unconfirmed_or_stale_observation(change):
    repo=Repository(); app=app_for(repo)
    payload={'expected_identity_hash':account_ref_hash('ibkr_paper','L'),'environment':'LIVE','confirm_environment':True}
    revision='3'
    if change=='no-confirm': payload['confirm_environment']=False
    if change=='stale-revision': revision='2'
    if change=='stale-observation': payload['expected_identity_hash']=account_ref_hash('ibkr_paper','P')
    if change=='unknown-environment': payload['environment']='UNKNOWN'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture',headers={'X-Broker-Admin-Token':'fixture-admin','If-Match':revision}) as client:
        response=await client.post('/broker/admin/profiles/ib/accounts/register-observed',json=payload)
        assert response.status_code in (409,422)
        assert not repo.writes
        assert repo.profile.current_broker_account_id=='paper'


@pytest.mark.asyncio
async def test_registration_requires_internal_auth_and_refreshes_only_identity_cache():
    repo=Repository(); app=app_for(repo)
    app.state.refresh_active_account_binding=AsyncMock()
    payload={'expected_identity_hash':account_ref_hash('ibkr_paper','L'),'environment':'LIVE','confirm_environment':True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        path='/broker/admin/profiles/ib/accounts/register-observed'
        assert (await client.post(path,json=payload)).status_code==401
        response=await client.post(path,json=payload,headers={'X-Broker-Admin-Token':'fixture-admin','If-Match':'3'})
        assert response.status_code==200
        assert len(repo.writes)==1
        app.state.refresh_active_account_binding.assert_awaited_once()
        assert repo.profile.current_broker_account_id=='paper'


@pytest.mark.asyncio
async def test_known_observed_account_funds_keep_own_ledger_without_selecting_it(monkeypatch):
    from src.broker_runner import account_service
    repo=Repository(); service=BrokerAccountProfileService(repo)
    native_snapshot=SimpleNamespace(broker_account_ref='L')
    monkeypatch.setattr(account_service,'normalize_account_summary',lambda *_:native_snapshot)
    assert await service.record_active_account_summary('ib',[SimpleNamespace(account='L')]) is True
    assert repo.writes==[('live',native_snapshot)]
    assert repo.profile.current_broker_account_id=='paper'
    assert repo.accounts[1]['status']=='disabled'


@pytest.mark.asyncio
async def test_fresh_connection_automatically_selects_stable_account_without_environment_label():
    repo=Repository(); service=BrokerAccountProfileService(repo)
    repo.accounts[1]['environment']='UNKNOWN'; repo.accounts[1]['environment_source']='UNKNOWN'
    async def bind(**kwargs):
        assert kwargs['profile'].revision==repo.profile.revision
        existing=next(row for row in repo.accounts if row['broker_account_ref']==kwargs['account_ref'])
        existing['status']='active'
        repo.profile.current_broker_account_id=existing['id']; repo.profile.revision+=1
        return True
    repo.bind_broker_account=bind
    result=await service.observe_connected_account('ib',[SimpleNamespace(account='L',currency='USD')],expected_revision=3)
    assert result=='live' and repo.profile.current_broker_account_id=='live'
    assert repo.accounts[1]['environment']=='UNKNOWN'
    assert repo.accounts[0]['broker_account_ref']=='P'
    # Switching back uses the same ID and preserves both independent rows.
    result=await service.observe_connected_account('ib',[SimpleNamespace(account='P',currency='USD')],expected_revision=4)
    assert result=='paper' and len(repo.accounts)==2


@pytest.mark.asyncio
async def test_stale_connection_snapshot_cannot_overwrite_new_selection():
    repo=Repository(); service=BrokerAccountProfileService(repo)
    repo.bind_broker_account=AsyncMock()
    with pytest.raises(BrokerAccountManagementError,match='Profile changed'):
        await service.observe_connected_account('ib',[SimpleNamespace(account='L',currency='USD')],expected_revision=2)
    repo.bind_broker_account.assert_not_awaited()
