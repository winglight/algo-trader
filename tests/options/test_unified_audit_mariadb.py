"""Real MariaDB projection, owner isolation and severity/time keyset pagination."""
import asyncio
import csv
import io
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.audit_queries import AuditQuery, audit_detail, audit_page
from src.options_service.list_exports import export_list
from src.options_service.repository import LocalOptionsRepository, wire
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
def test_unified_audit_sql_paging_lazy_details_and_owner_isolation():
    async def scenario():
        async with database() as (_,scope,_,sessions):
            owner, other = scope.account_id, scope.account_id+'-other'
            own_basket, foreign_basket = digest([owner,'own']), digest([owner,'other'])
            own_round, foreign_round = digest([owner,'round']), digest([owner,'foreign-round'])
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            sql='\n'.join(source.split('-- ATI_OPTIONS_V9_'+block+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+block+'_END')[0]
                for block in ['LOCAL_ORCHESTRATION','LOCAL_IMPORTS'])
            context=dict(broker='IBKR',environment='PAPER',account_id='audit-fixture',profile_id='paper')
            legs=[dict(ratio=1,leg_id='call',contract=dict(underlying='SPY',right='CALL',strike='500',expiry='2026-11-20'))]
            spec=dict(plan_version=1,legs=legs,template_pins=[],entry_policy=dict(valid_from='2026-10-24T13:30:00Z',
                entry_deadline='2026-10-24T15:00:00Z',trade_date='2026-10-24'),exit_policy=dict(due_at='2026-10-24T19:55:00Z',overnight=False))
            async with sessions() as session:
                for statement in sql.split(';'):
                    if statement.strip(): await session.execute(statement)
                for who,basket,round_id in [(owner,own_basket,own_round),(other,foreign_basket,foreign_round)]:
                    await session.execute('''INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash)
                        VALUES (:id,:owner,:id,:context,:hash)''',dict(id=basket,owner=who,context=wire(context),hash=digest(context)))
                    plan=dict(spec={**spec,'basket_id':basket})
                    await session.execute('''INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash)
                        VALUES (:id,:basket,1,:payload,:hash)''',dict(id=basket,basket=basket,payload=wire(plan),hash=digest(plan)))
                    await session.execute('UPDATE option_local_basket SET current_plan_id=:id WHERE basket_id=:id',dict(id=basket))
                    origin=dict(subject=who,selection=dict(structure='LONG_CALL',underlying='SPY',legs=legs))
                    await session.execute('INSERT INTO option_local_origin (source_key,basket_id,payload,payload_hash) VALUES (:id,:id,:payload,:hash)',
                        dict(id=basket,payload=wire(origin),hash=digest(origin)))
                    frozen=dict(round_id=round_id,basket_id=basket,state='OPEN',reasons=[],
                        entry_request=dict(context=context,spec=plan['spec']),
                        local_observation=dict(last_error='LATER_ERROR',exception=dict(stack_trace='current unrelated error stack')))
                    await session.execute('''INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,payload,payload_hash)
                        VALUES (:id,:basket,'2026-10-24',1,:payload,:hash)''',dict(id=round_id,basket=basket,payload=wire(frozen),hash=digest(frozen)))
            repository=LocalOptionsRepository(sessions)
            async def append(payload, *, who=owner, kind='round.state', identity=own_round, aggregate='ExecutionRound', at=None, target=context):
                async with sessions() as session:
                    event=await repository.events.append(session,subject=who,aggregate_type=aggregate,aggregate_id=identity,
                        aggregate_version=1,target=target,event_type=kind,command_id=None,payload=payload)
                    if at:
                        event['event_time']=at
                        await session.execute('UPDATE option_local_event SET payload=:payload,payload_hash=:hash WHERE event_id=:id',
                            dict(payload=wire(event),hash=digest(event),id=event['event_id']))
                return event
            try:
                for index in range(15):
                    await append(dict(state='OPEN',reasons=[],large_unneeded_payload='private-detail-'+('x'*10000)),
                        at=f'2026-10-24T14:{index:02d}:00Z')
                await append(dict(phase='OBSERVING',reasons=[],exception=dict(type='RuntimeError',code=None,stack_trace='selected failure stack')),
                    kind='control.state',at='2026-10-24T13:00:00Z')
                await append(dict(state='ARMED',reasons=[],local_observation=dict(last_error='LOCAL_OPENING_UNAVAILABLE',
                    exception=dict(stack_trace='round failure stack'))),at='2026-10-24T12:00:00Z')
                await append(dict(state='MANUAL_REQUIRED',reasons=['ORDER_OVERFILLED']),at='2026-10-24T11:00:00Z')
                await append(dict(state='OPEN',reasons=[]),who=other,identity=foreign_round)
                # An owned event containing a mismatched retained reference
                # must not gain access to another owner's round metadata.
                await append(dict(state='OPEN',reasons=[]),identity=foreign_round,at='2026-10-24T10:00:00Z')
                first=await audit_page(repository,owner,AuditQuery())
                assert len(first['items'])==10 and first['next_cursor']
                assert [item['severity'] for item in first['items'][:3]]==['CRITICAL','ERROR','ERROR']
                assert 'private-detail' not in wire(first) and 'failure stack' not in wire(first)
                assert 'current unrelated error' not in wire(first)
                assert all('payload' not in item and 'causation_command_id' not in item for item in first['items'])
                all_items=first['items'];cursor=first['next_cursor']
                # New critical event is outside the pagination snapshot.
                await append(dict(state='MANUAL_REQUIRED',reasons=['GLOBAL_HALT']),at='2026-10-24T20:00:00Z')
                await append(dict(reasons=['LOCAL_RUNTIME_ERROR'],exception=dict(stack_trace='runtime stack')),
                    kind='runtime.error',target=None,at='2026-10-24T21:00:00Z')
                while cursor:
                    page=await audit_page(repository,owner,AuditQuery(cursor=cursor))
                    all_items+=page['items'];cursor=page['next_cursor']
                assert len(all_items)==19 and len({item['sequence'] for item in all_items})==19
                foreign_ref=next(item for item in all_items if item['aggregate_id']==foreign_round)
                assert foreign_ref['round_id'] is None and foreign_ref['basket_id'] is None
                assert foreign_ref['underlying'] is None and foreign_ref['template_pins']==[]
                assert '500' not in foreign_ref['basket_name']
                for who,query in [(other,AuditQuery(cursor=first['next_cursor'])),
                    (owner,AuditQuery(cursor=first['next_cursor'],direction='asc')),
                    (owner,AuditQuery(cursor=first['next_cursor'],severity='INFO'))]:
                    with pytest.raises(OptionDomainError,match='QUERY_CURSOR_INVALID'):
                        await audit_page(repository,who,query)
                timed=await audit_page(repository,owner,AuditQuery(sort='time',direction='asc',limit=2))
                assert timed['items'][0]['event_time']=='2026-10-24T10:00:00Z'
                timed2=await audit_page(repository,owner,AuditQuery(sort='time',direction='asc',limit=2,cursor=timed['next_cursor']))
                assert timed2['items'][0]['event_time']=='2026-10-24T12:00:00Z'
                empty=await audit_page(repository,owner,AuditQuery(event_type='missing',basket_search='买入看涨'))
                assert empty['items']==[] and [item['id'] for item in empty['filter_options']['baskets']]==[own_basket]
                assert not empty['filter_options']['baskets_more']
                runtime=await audit_page(repository,owner,AuditQuery(event_type='runtime.error',environment='PAPER'))
                assert len(runtime['items'])==1 and runtime['items'][0]['severity']=='ERROR'
                assert runtime['items'][0]['execution_target']['environment']=='PAPER'
                failure=next(item for item in all_items if item['event_type']=='control.state')
                detail=await audit_detail(repository,owner,failure['sequence'])
                assert detail['diagnostics']['stack_traces']==[dict(label='日志发生时',stack='selected failure stack')]
                assert detail['calendar']['expiry_dates']==['2026-11-20']
                success=next(item for item in all_items if item['severity']=='INFO' and item['round_id']==own_round)
                historical=await audit_detail(repository,owner,success['sequence'])
                assert not historical['diagnostics']['stack_available'] and historical['diagnostics']['reasons']==[]
                assert historical['current_diagnostics']['stack_available']
                with pytest.raises(OptionDomainError,match='AUDIT_EVENT_NOT_FOUND'):
                    await audit_detail(repository,other,failure['sequence'])
                with pytest.raises(OptionDomainError,match='BASKET_NOT_FOUND'):
                    await audit_page(repository,other,AuditQuery(basket_id=own_basket))
                trace=await audit_page(repository,owner,AuditQuery(limit=1),include_trace=True)
                assert 'payload_hash' in trace['items'][0] and 'causation_command_id' in trace['items'][0]
                content,headers=await export_list(repository,owner,AuditQuery(),'audit')
                assert len(list(csv.DictReader(io.StringIO(content))))==21
                assert headers['X-Options-Row-Count']=='21'
            finally:
                async with sessions() as session:
                    for who in [owner,other]:
                        for table in ['option_local_event','option_local_event_cursor']:
                            await session.execute('DELETE FROM '+table+' WHERE subject=:subject',dict(subject=who))
                    for basket in [own_basket,foreign_basket]:
                        for table in ['option_local_round','option_local_origin','option_local_plan','option_local_basket']:
                            await session.execute('DELETE FROM '+table+' WHERE basket_id=:id',dict(id=basket))
    asyncio.run(scenario())
