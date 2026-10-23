"""Persistent report reuse across visits/processes, concurrency and calendar ranges."""
import asyncio
from copy import deepcopy
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4
import pytest
from src.options_service.repository import LocalOptionsRepository
from src.options_service.funnel_review import FunnelPeriodQuery, funnel_period_page
from src.options_service.funnel_snapshots import settled_day, invalidate_scope
from tests.options.test_execution_funnel import result
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark=pytest.mark.integration


def closed_page(day='2020-10-05'):
    page=result();page['trade_date']=day;page['session']['status']='ENDED_WITH_GAPS'
    return page


async def install(sessions):
    sql=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text().split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_END')[0]
    async with sessions() as s:
        for statement in sql.split(';'):
            if statement.strip():await s.execute(statement)


def test_close_report_is_durable_serialized_and_ai_is_a_separate_overlay():
    async def scenario():
        async with database() as (_,_,_,sessions):
            await install(sessions)
            repo=LocalOptionsRepository(sessions);subject='snap-'+uuid4().hex
            async with sessions() as s:
                await s.execute('INSERT INTO option_local_event_cursor(subject,sequence) VALUES(:subject,1)',dict(subject=subject))
            q=FunnelPeriodQuery(trade_date='2020-10-05',environment='PAPER')
            builder=AsyncMock(side_effect=lambda *a:deepcopy(closed_page()))
            ai=AsyncMock(return_value=None)
            try:
                with patch('src.options_service.funnel_review.funnel_page',builder),patch('src.options_service.funnel_review.latest_event',ai):
                    first,second=await asyncio.gather(funnel_period_page(repo,subject,q),funnel_period_page(repo,subject,q))
                    assert builder.await_count==1,'Concurrent first visits build one report.'
                    assert first['statistics_snapshot']['status']=='SEALED'
                    assert first==second
                    # A new repository simulates a process restart; AI updates never rebuild statistics.
                    ai.return_value=dict(payload=dict(packet_hash=first['packet_hash'],status='EXTERNAL_UNVERIFIED',hypotheses=[]))
                    third=await funnel_period_page(LocalOptionsRepository(sessions),subject,q)
                    assert builder.await_count==1 and third['external_analysis']['current']
                    assert third['as_of']==first['as_of'] and third['statistics_snapshot']==first['statistics_snapshot']
                    # Reports cannot cross an owner, environment or research scope.
                    for owner,query in [(subject+'-other',q),(subject,q.model_copy(update=dict(environment='LIVE'))),(subject,q.model_copy(update=dict(scope_id='other')))]:
                        await funnel_period_page(repo,owner,query)
                    assert builder.await_count==4
                    # Only explicit correction of this scope invalidates its snapshots.
                    async with sessions() as s:await invalidate_scope(s,subject,q)
                    await funnel_period_page(repo,subject,q)
                    assert builder.await_count==5
            finally:
                async with sessions() as s:
                    await s.execute('DELETE FROM option_local_analysis_snapshot WHERE subject IN (:a,:b)',dict(a=subject,b=subject+'-other'))
                    await s.execute('DELETE FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())


def test_pending_financial_facts_are_not_frozen_or_converted_to_zero():
    async def scenario():
        async with database() as (_,_,_,sessions):
            await install(sessions)
            repo=LocalOptionsRepository(sessions);subject='pending-'+uuid4().hex
            q=FunnelPeriodQuery(trade_date='2020-10-05',environment='PAPER')
            page=closed_page();page['items'][-1]['pnl'][0]['fees_status']='PENDING';page['items'][-1]['pnl'][0]['net_pnl']=None
            builder=AsyncMock(side_effect=lambda *a:deepcopy(page))
            try:
                async with sessions() as s:await s.execute('INSERT INTO option_local_event_cursor(subject,sequence) VALUES(:subject,1)',dict(subject=subject))
                with patch('src.options_service.funnel_review.funnel_page',builder),patch('src.options_service.funnel_review.latest_event',AsyncMock(return_value=None)):
                    first=await funnel_period_page(repo,subject,q)
                    assert first['statistics_snapshot']['status']=='PENDING' and first['items'][-1]['pnl'][0]['net_pnl'] is None
                    await funnel_period_page(repo,subject,q);assert builder.await_count==1
                    page=closed_page()
                    async with sessions() as s:await s.execute('UPDATE option_local_event_cursor SET sequence=2 WHERE subject=:subject',dict(subject=subject))
                    final=await funnel_period_page(repo,subject,q)
                    assert final['statistics_snapshot']['status']=='SEALED' and builder.await_count==2
            finally:
                async with sessions() as s:
                    await s.execute('DELETE FROM option_local_analysis_snapshot WHERE subject=:subject',dict(subject=subject))
                    await s.execute('DELETE FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())


def test_calendar_ranges_reuse_saved_days_and_aggregate_only_when_inputs_change():
    async def scenario():
        async with database() as (_,_,_,sessions):
            await install(sessions)
            repo=LocalOptionsRepository(sessions);subject='range-'+uuid4().hex
            q=FunnelPeriodQuery(trade_date='2020-10-05',period='MONTH',environment='PAPER')
            builder=AsyncMock(side_effect=lambda *a:deepcopy(closed_page(str(a[2].trade_date))))
            from src.options_service.funnel_review import aggregate_period
            try:
                with patch('src.options_service.funnel_review.funnel_page',builder),patch('src.options_service.funnel_review.latest_event',AsyncMock(return_value=None)),patch('src.options_service.funnel_review.known_days',AsyncMock(return_value=['2020-10-05'])),patch('src.options_service.funnel_review.aggregate_period',wraps=aggregate_period) as aggregate:
                    first=await funnel_period_page(repo,subject,q)
                    second=await funnel_period_page(LocalOptionsRepository(sessions),subject,q.model_copy(update=dict(trade_date=q.trade_date.replace(day=22))))
                    assert first['statistics_snapshot']['status']=='SEALED'
                    assert first['packet_hash']==second['packet_hash'] and first['statistics_snapshot']==second['statistics_snapshot']
                    assert second['trade_date']=='2020-10-22'
                    assert aggregate.call_count==1 and builder.await_count==1
                    # A deliberately corrected research day also invalidates its enclosing month.
                    async with sessions() as s:await invalidate_scope(s,subject,q)
                    await funnel_period_page(repo,subject,q)
                    assert aggregate.call_count==2 and builder.await_count==2
            finally:
                async with sessions() as s:await s.execute('DELETE FROM option_local_analysis_snapshot WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())


def test_current_range_reuses_inputs_then_seals_when_calendar_period_ends():
    async def scenario():
        async with database() as (_,_,_,sessions):
            await install(sessions)
            repo=LocalOptionsRepository(sessions);subject='boundary-'+uuid4().hex
            repo.now=AsyncMock(return_value=datetime(2020,10,23,12,tzinfo=timezone.utc))
            q=FunnelPeriodQuery(trade_date='2020-10-05',period='MONTH',environment='PAPER')
            from src.options_service.funnel_review import aggregate_period
            builder=AsyncMock(side_effect=lambda *a:deepcopy(closed_page()))
            try:
                with patch('src.options_service.funnel_review.funnel_page',builder),patch('src.options_service.funnel_review.latest_event',AsyncMock(return_value=None)),patch('src.options_service.funnel_review.known_days',AsyncMock(return_value=['2020-10-05'])) as days,patch('src.options_service.funnel_review.aggregate_period',wraps=aggregate_period) as aggregate:
                    first=await funnel_period_page(repo,subject,q)
                    second=await funnel_period_page(repo,subject,q)
                    assert first['statistics_snapshot']['status']=='OPEN'
                    assert first['statistics_snapshot']==second['statistics_snapshot']
                    assert aggregate.call_count==1 and builder.await_count==1
                    repo.now.return_value=datetime(2020,11,1,12,tzinfo=timezone.utc)
                    final=await funnel_period_page(repo,subject,q)
                    assert final['statistics_snapshot']['status']=='SEALED' and aggregate.call_count==2
                    scans=days.await_count
                    await funnel_period_page(repo,subject,q)
                    assert days.await_count==scans,'Fixed periods skip even the source-date scan.'
                    assert builder.await_count==1
            finally:
                async with sessions() as s:await s.execute('DELETE FROM option_local_analysis_snapshot WHERE subject=:subject',dict(subject=subject))
    asyncio.run(scenario())


def test_open_day_and_unknown_execution_never_seal():
    page=closed_page();assert settled_day(page)
    page['session']['status']='OPEN_OR_PREPARING';assert not settled_day(page)
    page=closed_page();page['unknown_execution_combinations']=1;assert not settled_day(page)
    page=closed_page();page['items'][-1]['rounds'][0]['state']='PROTECTED';assert not settled_day(page)
