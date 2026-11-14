"""Real profile CAS/SQL and context guards using isolated SQLite, no broker source."""
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options import ibkr_fees as fees
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.account_models import AdapterType, ManagementMode, ReleaseTier
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_security import config_fingerprint
from src.broker_runner.account_service import BrokerAccountProfileService, BrokerAccountManagementError
from src.broker_runner.database_registry import DatabaseProfileAdapterFactory
from src.broker_runner.option_fee_profiles import IBOptionFeeProfiles
from src.broker_runner.options_context_repository import VerifiedOptionConnection
from tests.broker_runner.test_options_context_mariadb import runtime


class Repository(BrokerAccountRepository):
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''CREATE TABLE broker_adapter_profiles (
          id TEXT, profile_id TEXT PRIMARY KEY, adapter_type TEXT, display_name TEXT, environment TEXT,
          management_mode TEXT, enabled INTEGER, lifecycle_status TEXT, configuration_status TEXT,
          diagnostic_codes_json TEXT, config_schema_version TEXT, config_json TEXT, config_fingerprint TEXT,
          current_broker_account_id TEXT, revision INTEGER, created_by TEXT, updated_by TEXT,
          created_at TEXT, updated_at TEXT, deleted_at TEXT);
          CREATE TABLE broker_profile_operations (operation_id TEXT, operation_type TEXT, profile_id TEXT,
          status TEXT, step TEXT, idempotency_key TEXT UNIQUE, actor TEXT, correlation_id TEXT,
          previous_revision INTEGER, target_revision INTEGER, recovery_json TEXT, created_at TEXT,
          updated_at TEXT, completed_at TEXT, error_code TEXT, secret_free_error_message TEXT);
          CREATE TABLE broker_adapter_profile_credentials (profile_id TEXT PRIMARY KEY,secrets_json TEXT,
          updated_by TEXT,updated_at TEXT);''')
        now = '2026-11-14T00:00:00+00:00'
        config = dict(ib_flex_query_id='123', ib_flex_accounts='DU-fixture', stock_fee='preserved')
        self.db.execute('INSERT INTO broker_adapter_profiles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
          ('profile-uuid','profile-a','ibkr_paper','IB PAPER','PAPER','deployment_singleton',1,'ready','valid',
           '[]','ibkr-deployment.v2',json.dumps(config),config_fingerprint(config),'legacy-a',7,'fixture','fixture',now,now,None))
        self.db.execute('INSERT INTO broker_adapter_profile_credentials VALUES (?,?,?,?)',
            ('profile-uuid',json.dumps({'ib_flex_token':'fixture-only'}),'fixture',now))
        self.db.commit()
        self.fail_before_receipt = False
        @asynccontextmanager
        async def sessions():
            repo = self
            class Result:
                def __init__(self, cursor): self.cursor=cursor; self.rowcount=cursor.rowcount
                def mappings(self): return self
                def first(self):
                    row=self.cursor.fetchone()
                    return dict(row) if row else None
            class Session:
                async def execute(self, sql, params=()):
                    if repo.fail_before_receipt and "status = 'completed'" in sql:
                        repo.fail_before_receipt=False
                        raise RuntimeError('fixture crash after fee CAS before receipt')
                    sql=sql.replace(' FOR UPDATE','').replace('UTC_TIMESTAMP(6)','CURRENT_TIMESTAMP')
                    return Result(repo.db.execute(sql,params))
                async def commit(self): repo.db.commit()
                async def rollback(self): repo.db.rollback()
            yield Session()
        self._session_factory=sessions
        self.account = dict(id='legacy-a',profile_id='profile-uuid',broker_account_ref='DU-fixture',
            broker_account_masked='*fixture',status='active',deleted_at=None)
    async def execute(self, sql, params=()):
        sql = sql.replace('UTC_TIMESTAMP(6)', 'CURRENT_TIMESTAMP').replace('INSERT IGNORE', 'INSERT OR IGNORE')
        if 'ADD COLUMN IF NOT EXISTS connection_revision' in sql:
            if not any(row['name'] == 'connection_revision' for row in self.db.execute('PRAGMA table_info(broker_adapter_profiles)')):
                self.db.execute('ALTER TABLE broker_adapter_profiles ADD COLUMN connection_revision BIGINT NULL')
            return N(rowcount=0)
        if "ON DUPLICATE KEY UPDATE secrets_json" in sql:
            sql = sql.split("ON DUPLICATE KEY UPDATE", 1)[0] + "ON CONFLICT(profile_id) DO UPDATE SET secrets_json=excluded.secrets_json, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP"
        cursor = self.db.execute(sql, params); self.db.commit()
        return N(rowcount=cursor.rowcount)
    async def fetch_one(self, sql, params=()):
        row = self.db.execute(sql.replace(' FOR UPDATE',''), params).fetchone()
        return dict(row) if row else None
    async def get_adapter_type(self, _):
        return AdapterType('ibkr_paper','IB','1','1',ManagementMode.DEPLOYMENT_SINGLETON,ReleaseTier.PUBLIC,'v2',
            config_schema={'properties':{'ib_flex_query_id':{'type':'string'},'ib_flex_accounts':{'type':'string'},
            'ib_flex_token':{'type':'string','writeOnly':True}}})
    async def account_view(self, account_id): return self.account if account_id == 'legacy-a' else None
    async def fund_state(self, _): return None


@pytest.fixture
def profile_service():
    repo = Repository()
    return BrokerAccountProfileService(repo)


@pytest.mark.asyncio
async def test_migration_backfills_once_and_absent_fees_stay_unsaved(profile_service):
    repo = profile_service.repository
    before = await repo.get_profile('profile-a')
    assert before.connection_revision is None and before.effective_connection_revision == 7
    await repo.ensure_profile_connection_storage()
    api = IBOptionFeeProfiles(profile_service)
    settings = await api.settings('profile-a')
    assert settings['configured'] is False and settings['config'] is None and settings['config_hash'] is None
    assert settings['default_draft']['tax_rate'] is None and settings['default_draft']['monthly_contracts'] is None
    assert (await repo.get_profile('profile-a')).config == before.config
    await repo.execute('UPDATE broker_adapter_profiles SET revision=8')
    await repo.ensure_profile_connection_storage()
    current = await repo.get_profile('profile-a')
    assert current.revision == 8 and current.connection_revision == 7


@pytest.mark.asyncio
async def test_fee_cas_preserves_all_profile_settings_credentials_and_exact_retry(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    api=IBOptionFeeProfiles(profile_service); config=fees.default_draft()
    original = await repo.get_profile('profile-a')
    result = await api.configure('profile-a',config,expected_revision=7,actor='fixture',idempotency_key='one',correlation_id='test')
    current=await repo.get_profile('profile-a')
    assert result['revision']==8 and current.connection_revision==7
    assert {k:v for k,v in current.config.items() if k!='ib_options_fees'}==original.config
    assert await repo.get_profile_secrets(current.id)=={'ib_flex_token':'fixture-only'}
    assert (await api.source('profile-a'))['config_hash']==fees.config_hash(fees.IBKROptionFeeConfig())
    await api.configure('profile-a',config,expected_revision=7,actor='fixture',idempotency_key='one',correlation_id='retry')
    assert (await repo.get_profile('profile-a')).revision==8
    with pytest.raises(BrokerAccountManagementError,match='another exact'):
        await api.configure('profile-a',{**config,'plan':'LITE'},expected_revision=7,actor='fixture',idempotency_key='one',correlation_id='bad')
    with pytest.raises(BrokerAccountManagementError) as stale:
        await api.configure('profile-a',{**config,'plan':'LITE'},expected_revision=7,actor='fixture',idempotency_key='two',correlation_id='stale')
    assert stale.value.status_code==412 and (await repo.get_profile('profile-a')).config==current.config


@pytest.mark.asyncio
async def test_fee_save_keeps_bound_context_but_secret_update_invalidates(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='oa-fixture',profile_id='profile-a',expected_generation=1)
    context,request,adapter,_,_,_=runtime(N(activate=AsyncMock(return_value=target),guard=AsyncMock()),'fixture',broker='IBKR')
    context.profiles=profile_service
    request=replace(request,profile_revision=7)
    repo.account['broker_account_ref']=adapter.native
    first=await context.establish(request)
    # An already-bound pre-migration proof lacks the new optional field.
    old_proof, bound_target, native = context._bound
    context._bound = (old_proof.model_copy(update={'connection_revision': None}), bound_target, native)
    await IBOptionFeeProfiles(profile_service).configure('profile-a',fees.default_draft(),expected_revision=7,
        actor='fixture',idempotency_key='fee',correlation_id='test')
    assert (await context.guard(first.scope))[0] is adapter
    assert (await context.current_target()) == target
    assert context._bound[0].profile_revision == 7
    assert adapter.summary_calls == 1
    # Establishing after fees still preserves the real control-plane revision.
    context._bound=None
    await context.establish(replace(request,profile_revision=8))
    assert context._bound[0].profile_revision==8 and context._bound[0].connection_revision==7
    await profile_service.update_profile('profile-a', {'secret_action':'replace','secrets':{'ib_flex_token':'new-fixture'}},
        expected_revision=8,actor='fixture')
    assert (await repo.get_profile('profile-a')).connection_revision==9
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await context.guard(first.scope)


@pytest.mark.asyncio
async def test_later_flex_save_preserves_fee_metadata_and_existing_stock_settings(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    api=IBOptionFeeProfiles(profile_service)
    await api.configure('profile-a',fees.default_draft(),expected_revision=7,actor='fixture',idempotency_key='fee',correlation_id='test')
    await profile_service.configure_flex('profile-a',{'config':{'ib_flex_query_id':'456','ib_flex_accounts':'DU-fixture'}},
        expected_revision=8,actor='fixture',idempotency_key='flex',correlation_id='test')
    profile=await repo.get_profile('profile-a')
    assert profile.config['ib_options_fees']==fees.default_draft() and profile.config['stock_fee']=='preserved'
    assert profile.config['ib_flex_query_id']=='456'
    assert await repo.get_profile_secrets(profile.id)=={'ib_flex_token':'fixture-only'}


def test_old_proof_hash_stays_identical_and_fee_config_not_sent_to_native_factory():
    data=dict(broker='IBKR',environment='PAPER',native_identity_hash='a'*64,profile_id='p',profile_account_id='a',
        profile_revision=7,runner_instance_id='runner',connection_nonce='socket',connected_at='2026-11-14T00:00:00Z')
    proof=VerifiedOptionConnection(**data)
    assert proof.connection_id==digest(data)
    config={'ib_options_fees':fees.default_draft(),'stock_fee':'preserved'}
    factory=DatabaseProfileAdapterFactory()
    assert factory.settings('ibkr_paper','p',config,{})=={'stock_fee':'preserved'}

@pytest.mark.asyncio
async def test_metadata_rename_keeps_connection_but_actual_connection_config_fences(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    await profile_service.update_profile('profile-a', {'display_name':'renamed'},expected_revision=7,actor='fixture')
    assert (await repo.get_profile('profile-a')).connection_revision==7
    # Genuine connection/secret mutations retain the guard, even after metadata revisions.
    await profile_service.update_profile('profile-a', {'secret_action':'clear'},expected_revision=8,actor='fixture')
    assert (await repo.get_profile('profile-a')).connection_revision==9
    assert await repo.get_profile_secrets('profile-uuid') is None


@pytest.mark.asyncio
async def test_current_source_is_typed_unconfigured_or_exact_current_target(profile_service):
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.options.http_errors import option_error_response
    from src.broker_runner.option_fee_routes import router
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='oa-fixture',profile_id='profile-a',expected_generation=4)
    current=N(profiles=profile_service,active_profile=lambda:'profile-a',selected_profile=AsyncMock(return_value='profile-a'),
        switch_guard=AsyncMock(),current_target=AsyncMock(return_value=target),scope=lambda x:x,guard=AsyncMock())
    app=FastAPI(); app.include_router(router)
    app.state.option_context=current; app.state.options_service_auth=N(authenticate=lambda *a,**k:None)
    app.add_exception_handler(OptionDomainError,option_error_response)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        response=await client.post('/broker/options/v1/fees/current',json={})
        parsed=fees.IBKROptionFeeSourceResponse.model_validate(response.json())
        assert not parsed.configured and parsed.profile_source is None
        current.current_target.assert_not_awaited()
        await IBOptionFeeProfiles(profile_service).configure('profile-a',fees.default_draft(),expected_revision=7,
            actor='fixture',idempotency_key='configured',correlation_id='test')
        response=await client.post('/broker/options/v1/fees/current',json={})
        parsed=fees.IBKROptionFeeSourceResponse.model_validate(response.json())
        assert parsed.configured and parsed.profile_source.context==target
        assert parsed.profile_revision==8 and parsed.connection_revision==7
        assert parsed.config_hash==fees.config_hash(parsed.config)
        assert (await client.post('/broker/options/v1/fees/current',json={'profile_id':'other'})).status_code==422
        assert (await client.post('/broker/options/v1/fees/current?profile=other',json={})).status_code==422
        current.current_target=AsyncMock(return_value=target.model_copy(update={'profile_id':'other'}))
        assert (await client.post('/broker/options/v1/fees/current',json={})).status_code==409

@pytest.mark.asyncio
async def test_admin_fee_patch_uses_existing_auth_cas_and_never_calls_adapter(profile_service):
    import httpx
    from fastapi import FastAPI
    from src.broker_runner.account_routes import router
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    app=FastAPI(); app.include_router(router)
    app.state.broker_account_profile_service=profile_service
    app.state.broker_admin_api_token='fixture-admin'
    app.state.active_profile_id='profile-a'
    adapter=N(start=AsyncMock(),close=AsyncMock(),configure_option_flex=AsyncMock())
    app.state.adapter=adapter
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
        path='/broker/admin/profiles/profile-a/option-fees'
        assert (await client.get(path)).status_code==401
        headers={'X-Broker-Admin-Token':'fixture-admin','If-Match':'"7"','Idempotency-Key':'http-fixture'}
        before=await client.get(path,headers=headers)
        assert before.status_code==200 and not before.json()['configured']
        missing=await client.patch(path,json={'config':fees.default_draft()},headers={'X-Broker-Admin-Token':'fixture-admin'})
        assert missing.status_code==428
        response=await client.patch(path,json={'config':fees.default_draft()},headers=headers)
        assert response.status_code==200 and response.headers['etag']=='"8"'
        assert response.json()['connection_revision']==7
        assert (await client.patch(path,json={'config':fees.default_draft(),'secrets':{'key':'rejected'}},headers=headers)).status_code==422
        adapter.start.assert_not_awaited(); adapter.close.assert_not_awaited(); adapter.configure_option_flex.assert_not_awaited()

@pytest.mark.asyncio
async def test_crash_rolls_back_cas_and_exact_running_request_resumes_once(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    api=IBOptionFeeProfiles(profile_service)
    before=await repo.get_profile('profile-a')
    repo.fail_before_receipt=True
    args=dict(expected_revision=7,actor='fixture',idempotency_key='crash',correlation_id='test')
    with pytest.raises(RuntimeError,match='crash after fee CAS'):
        await api.configure('profile-a',fees.default_draft(),**args)
    rolled_back=await repo.get_profile('profile-a')
    assert rolled_back.revision==7 and rolled_back.config==before.config
    operation=await repo.get_operation_by_idempotency_key('crash')
    assert operation['status']=='running' and operation['target_revision'] is None
    with pytest.raises(BrokerAccountManagementError,match='another exact'):
        await api.configure('profile-a',{**fees.default_draft(),'plan':'LITE'},**args)
    completed=await api.configure('profile-a',fees.default_draft(),**args)
    assert completed['revision']==8 and completed['connection_revision']==7
    operation=await repo.get_operation_by_idempotency_key('crash')
    assert operation['status']=='completed' and operation['target_revision']==8
    await api.configure('profile-a',fees.default_draft(),**args)
    assert (await repo.get_profile('profile-a')).revision==8

@pytest.mark.asyncio
async def test_late_failure_cannot_overwrite_completed_fee_receipt(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    result=await IBOptionFeeProfiles(profile_service).configure('profile-a',fees.default_draft(),
        expected_revision=7,actor='fixture',idempotency_key='late-error',correlation_id='test')
    await repo.fail_operation(result['operation_id'],code='LATE_FAILURE',message='fixture late writer',only_running=True)
    operation=await repo.get_operation(result['operation_id'])
    assert operation['status']=='completed' and operation['target_revision']==8 and operation['error_code'] is None

@pytest.mark.asyncio
async def test_explicit_context_response_uses_current_metadata_without_rebinding(profile_service):
    from ati_shared_sdk.common.broker.options_validation import validate_read_response
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='oa-fixture',profile_id='profile-a',expected_generation=1)
    durable=N(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,request,adapter,_,_,_=runtime(durable,'fixture',broker='IBKR')
    context.profiles=profile_service; request=replace(request,profile_revision=7)
    repo.account['broker_account_ref']=adapter.native
    first=await context.establish(request)
    await IBOptionFeeProfiles(profile_service).configure('profile-a',fees.default_draft(),expected_revision=7,
        actor='fixture',idempotency_key='explicit-context-fees',correlation_id='test')
    current_request=replace(request,profile_revision=8)
    response=await context.establish(current_request)
    validate_read_response(current_request,response,adapter_id='ibkr_paper')
    assert response.profile_revision==8
    assert response.connection_id==first.connection_id and response.scope==first.scope
    assert context._bound[0].profile_revision==7 and context._bound[0].connection_revision==7
    assert adapter.summary_calls==1
    durable.activate.assert_awaited_once()

@pytest.mark.asyncio
async def test_explicit_context_rejects_initial_and_stale_metadata_cas(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='oa-fixture',profile_id='profile-a',expected_generation=1)
    durable=N(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,request,adapter,_,_,_=runtime(durable,'fixture',broker='IBKR')
    context.profiles=profile_service; request=replace(request,profile_revision=7)
    repo.account['broker_account_ref']=adapter.native
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await context.establish(replace(request,profile_revision=6))
    durable.activate.assert_not_awaited(); assert adapter.summary_calls==0
    first=await context.establish(request)
    await IBOptionFeeProfiles(profile_service).configure('profile-a',fees.default_draft(),expected_revision=7,
        actor='fixture',idempotency_key='stale-explicit-context',correlation_id='test')
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await context.establish(request)
    assert (await context.guard(first.scope))[0] is adapter
    assert context._bound[0].connection_id==first.connection_id
    durable.activate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',['fees','credentials','connection'])
async def test_explicit_context_final_guard_race_preserves_true_connection_fences(profile_service,mutation):
    from ati_shared_sdk.common.broker.options_validation import validate_read_response
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='oa-fixture',profile_id='profile-a',expected_generation=1)
    durable=N(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,request,adapter,_,_,_=runtime(durable,'fixture',broker='IBKR')
    context.profiles=profile_service; request=replace(request,profile_revision=7)
    repo.account['broker_account_ref']=adapter.native
    first=await context.establish(request)
    api=IBOptionFeeProfiles(profile_service)
    await api.configure('profile-a',fees.default_draft(),expected_revision=7,
        actor='fixture',idempotency_key='before-context-race',correlation_id='test')
    calls=[0]
    async def guarded(*args):
        calls[0]+=1
        if calls[0]!=2: return
        if mutation=='fees':
            await api.configure('profile-a',{**fees.default_draft(),'plan':'LITE'},expected_revision=8,
                actor='fixture',idempotency_key='during-context-race',correlation_id='test')
        elif mutation=='credentials':
            await profile_service.update_profile('profile-a',{'secret_action':'clear'},expected_revision=8,actor='fixture')
        else:
            context.connection_changed()
    durable.guard.side_effect=guarded
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        await context.establish(replace(request,profile_revision=8))
    durable.guard.side_effect=None
    if mutation=='fees':
        # A metadata CAS retry sees the authentic newer revision without fencing the socket/proof.
        current=replace(request,profile_revision=9)
        response=await context.establish(current)
        validate_read_response(current,response,adapter_id='ibkr_paper')
        assert response.profile_revision==9 and response.connection_id==first.connection_id
        assert response.scope==first.scope and context._bound[0].profile_revision==7
        assert (await context.guard(first.scope))[0] is adapter
        durable.activate.assert_awaited_once(); assert adapter.summary_calls==1
    else:
        with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
            await context.guard(first.scope)

@pytest.mark.asyncio
async def test_broker_fee_source_mode_preserves_backtest_rules_hash_and_connection(profile_service):
    repo=profile_service.repository; await repo.ensure_profile_connection_storage()
    api=IBOptionFeeProfiles(profile_service)
    await api.configure('profile-a',fees.default_draft(),expected_revision=7,
        actor='fixture',idempotency_key='saved-backtest-rules',correlation_id='test')
    before=await repo.get_profile('profile-a');config_hash=(await api.source('profile-a'))['config_hash']
    changed=await api.configure('profile-a',None,options_fee_source='BROKER',expected_revision=8,
        actor='fixture',idempotency_key='broker-source-mode',correlation_id='test')
    current=await repo.get_profile('profile-a')
    assert changed['revision']==9 and current.connection_revision==7
    assert current.config['ib_options_fees']==before.config['ib_options_fees']
    assert current.config['options_fee_source']=='BROKER'
    assert (await api.source('profile-a'))['config_hash']==config_hash
    settings=await api.settings('profile-a')
    assert settings['options_fee_source']=='BROKER' and settings['options_fee_source_saved']
    assert settings['local_fee_usage']=='BACKTEST_ONLY'
    await api.configure('profile-a',None,options_fee_source='BROKER',expected_revision=8,
        actor='fixture',idempotency_key='broker-source-mode',correlation_id='test')
    assert (await repo.get_profile('profile-a')).revision==9
    with pytest.raises(BrokerAccountManagementError):
        await api.configure('profile-a',None,options_fee_source='LOCAL',expected_revision=8,
            actor='fixture',idempotency_key='broker-source-mode',correlation_id='test')
    native=DatabaseProfileAdapterFactory().settings('ibkr_paper','fixture',current.config,{})
    assert 'ib_options_fees' not in native and 'options_fee_source' not in native
    assert all(native[k]==v for k,v in current.config.items() if k not in {'ib_options_fees','options_fee_source'})
