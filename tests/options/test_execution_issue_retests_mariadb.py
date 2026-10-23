import asyncio
from copy import deepcopy
from datetime import datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
from uuid import uuid4
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.repository import LocalOptionsRepository
from src.options_service.execution_issues import RecordIssueRetest,record_retest,issue_review
from tests.options.test_execution_funnel import result
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark=pytest.mark.integration


def test_retests_are_owned_persistent_and_never_infer_fills_from_terminal_state():
    async def scenario():
        async with database() as (_,_,_,sessions):
            # Use the installer parser for the two canonical blocks, no production DB.
            from scripts.maintenance.install_options_schema import schema_statements
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            async with sessions() as s:
                for statement in schema_statements(source):
                    if statement.startswith(('CREATE TABLE IF NOT EXISTS option_local_event ','CREATE TABLE IF NOT EXISTS option_local_event_cursor ')):
                        await s.execute(statement)
            repo=LocalOptionsRepository(sessions);owner='issue-'+uuid4().hex
            target=dict(broker='ALPACA',environment='PAPER',account_id='paper-fixture',profile_id='profile',expected_generation=1)
            round_=dict(round_id=owner+'-round',basket_id='basket',resource_version=3,state='CLOSED',reasons=[],
                entry_request=dict(context=target),grant=dict(trade_date='2026-10-23'),
                performance=dict(round_version=3,fill_count=2,opened_at='2026-10-23T14:00:00Z',closed_at='2026-10-23T14:01:00Z',
                    realized=True,reconciliation_complete=True,fees_status='UNKNOWN',net_pnl=None))
            service=N(repository=repo)
            async def owned(service,identity,subject):
                if subject!=owner:raise OptionDomainError('ROUND_NOT_FOUND','No owned round',status=404)
                return deepcopy(round_)
            def request(**kw):return RecordIssueRetest(issue_id='greeks',round_id=round_['round_id'],note='Fixture outcome, not an actual PAPER trade',**kw)
            try:
                with patch('src.options_service.round_views.round_detail',owned):
                    baseline=await record_retest(service,owner,request(),'baseline')
                    assert baseline['payload']['verification_status']=='PAPER_BASELINE_PASSED'
                    assert baseline['payload']['net_pnl'] is None
                    # Caller claiming recovery cannot turn a successful baseline into a fault-recovery pass.
                    unchanged=await record_retest(service,owner,request(scenario='FAULT_RECOVERY'),'not-exercised')
                    assert unchanged['payload']['verification_status']=='PAPER_BASELINE_PASSED'
                    with patch.object(repo,'now',AsyncMock(return_value=datetime(2026,10,23,13,59,tzinfo=timezone.utc))):
                        async with sessions() as s:
                            await repo.events.append(s,subject=owner,aggregate_type='Round',aggregate_id=round_['round_id'],aggregate_version=1,
                                target=target,event_type='round.state',command_id=None,payload=dict(reasons=['GREEKS_MISSING']))
                    recovered=await record_retest(service,owner,request(scenario='FAULT_RECOVERY'),'recovered')
                    assert recovered['payload']['verification_status']=='PAPER_RECOVERY_PASSED'
                    assert await record_retest(service,owner,request(scenario='FAULT_RECOVERY'),'recovered')==recovered
                    with pytest.raises(OptionDomainError,match='IDEMPOTENCY_CONFLICT'):
                        await record_retest(service,owner,request(),'recovered')
                    # A failed/no-fill CLOSED round cannot be promoted by an AI note or matching historic code.
                    round_['performance']['fill_count']=0;round_['performance']['opened_at']=None
                    failed=await record_retest(service,owner,request(scenario='FAULT_RECOVERY'),'no-fill')
                    assert failed['payload']['verification_status']=='FAILED' and not failed['payload']['execution_roundtrip_confirmed']
                    round_['performance'].update(fill_count=2,opened_at='2026-10-22T14:00:00Z')
                    old=await record_retest(service,owner,request(),'old')
                    assert old['payload']['verification_status']=='HISTORICAL_EVIDENCE_ONLY'
                    saved=deepcopy(round_['performance']);round_['performance']={};round_['preparation']={'retained':True}
                    pending=await record_retest(service,owner,request(),'projection-pending')
                    assert pending['payload']['verification_status']=='EVIDENCE_PENDING'
                    round_['performance']=saved;round_.pop('preparation')
                    with pytest.raises(OptionDomainError,match='ROUND_NOT_FOUND'):await record_retest(service,owner+'-other',request(),'foreign')
                    round_['entry_request']['context']['environment']='LIVE'
                    with pytest.raises(OptionDomainError,match='PAPER_RETEST_REQUIRED'):await record_retest(service,owner,request(),'live')
                page=result();page['items'][-1]['rounds'][0]['reason_codes']=['GREEKS_MISSING']
                review=await issue_review(LocalOptionsRepository(sessions),owner,page)
                entry=next(i for i in review['issues'] if i['issue_id']=='greeks')
                assert len(entry['retests'])==6 and entry['verification_status']=='EVIDENCE_PENDING'
                other=await issue_review(repo,owner+'-other',page)
                assert all(not x['retests'] for x in other['issues'])
            finally:
                async with sessions() as s:
                    await s.execute('DELETE FROM option_local_event WHERE subject=:subject',dict(subject=owner))
                    await s.execute('DELETE FROM option_local_event_cursor WHERE subject=:subject',dict(subject=owner))
    asyncio.run(scenario())
