"""The portfolio projection uses owned retained rows and stable existing paging."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.application import CreateBasket
from src.options_service.queries import LocalQueries,ListOptions
from src.options_service.repository import LocalOptionsRepository,wire
from tests.options.test_basket_summaries import projection
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark=pytest.mark.integration


def test_portfolio_summary_uses_actual_owned_page_without_remote_reads():
 async def scenario():
  async with database() as (_,scope,clock,sessions):
   root=Path(__file__).resolve().parents[2];sql=(root/'data/algo_trader.sql').read_text()
   async with sessions() as session:
    for name in ('LOCAL_ORCHESTRATION','LOCAL_IMPORTS'):
     block=sql.split('-- ATI_OPTIONS_V9_'+name+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+name+'_END')[0]
     for statement in '\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--')).split(';'):
      if statement.strip():await session.execute(statement)
   repo=LocalOptionsRepository(sessions);repo.now=AsyncMock(side_effect=lambda session:clock[0])
   subject=scope.account_id;target=ExecutionTarget(**scope.model_dump(),profile_id='fixture',expected_generation=1)
   identities=[subject+'-a',subject+'-b',subject+'-foreign']
   try:
    for index,identity in enumerate(identities):
     await repo.create(CreateBasket(basket_id=identity,execution_target=target),subject if index<2 else subject+'-other','create-'+identity)
     spec=json.loads((root/'tests/orders/fixtures/options-journal.json').read_text())['spec']
     spec.update(basket_id=identity,execution_target=target.model_dump(mode='json'))
     spec['entry_policy'].update(mode='MANUAL_START',daily_round_limit=2,total_round_limit=7)
     payload={'spec':spec}
     fact=projection(identity+'-round',net=str(index+5));fact['basket_id']=identity
     async with sessions() as session:
      await session.execute('INSERT INTO option_local_draft (basket_id,payload,payload_hash) VALUES (:id,:payload,:hash)',dict(id=identity,payload=wire(payload),hash=digest(payload)))
      await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,entry_counted,payload,payload_hash) VALUES (:round,:id,:day,1,'CLOSED',TRUE,:payload,:hash)",dict(round=fact['round_id'],id=identity,day='2026-10-05',payload='{}',hash=digest({})))
      await session.execute('INSERT INTO option_local_performance (round_id,basket_id,payload,payload_hash) VALUES (:round,:id,:payload,:hash)',dict(round=fact['round_id'],id=identity,payload=wire(fact),hash=digest(fact)))
    queries=LocalQueries(repo);first=await queries.list(subject,ListOptions(limit=1))
    assert first['next_cursor'] and first['counts']['total']==2
    second=await queries.list(subject,ListOptions(limit=1,cursor=first['next_cursor']))
    assert second['next_cursor'] is None
    returned=first['items']+second['items'];assert {item['basket_id'] for item in returned}==set(identities[:2])
    for item in returned:
     assert item['trading_summary']['mode']=='MANUAL_START' and item['trading_summary']['total_round_limit']==7
     assert item['round_occupancy']['used']==1
     assert item['performance_summary']['closed_rounds']==1
     assert item['performance_summary']['net_pnl'] in {'5','6'}
     assert item['performance_summary']['winning_rounds'] is None
     assert item['performance_summary']['unrealized_pnl'] is None
    assert (await queries.list(subject+'-unowned',ListOptions()))['items']==[]
   finally:
    async with sessions() as session:
     for identity in identities:
      for table in ('option_local_performance','option_local_round','option_local_draft','option_local_operation'):
       await session.execute(f'DELETE FROM {table} WHERE basket_id=:id',dict(id=identity))
      await session.execute('DELETE FROM option_local_basket WHERE basket_id=:id',dict(id=identity))
     for owner in (subject,subject+'-other'):
      for table in ('option_local_event','option_local_event_cursor'):await session.execute(f'DELETE FROM {table} WHERE subject=:id',dict(id=owner))
 asyncio.run(scenario())
