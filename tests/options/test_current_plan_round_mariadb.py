"""A saved plan cannot inherit a previous plan's completed lifecycle."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec, PlanVersion, ExecutionTarget
from src.options_service.application import CreateBasket
from src.options_service.repository import LocalOptionsRepository, wire
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
def test_detail_current_round_is_local_owner_scoped_and_plan_scoped():
    async def scenario():
        async with database() as (_, scope, clock, sessions):
            root=Path(__file__).resolve().parents[2]
            schema=(root/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                for name in ('LOCAL_ORCHESTRATION','LOCAL_IMPORTS'):
                    for statement in schema.split('-- ATI_OPTIONS_V9_'+name+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+name+'_END')[0].split(';'):
                        if statement.strip():await session.execute(statement)
            repo=LocalOptionsRepository(sessions);repo.now=AsyncMock(side_effect=lambda _:clock[0])
            target=ExecutionTarget(**scope.model_dump(),profile_id='profile',expected_generation=7)
            identity=scope.account_id
            spec=OptionExecutionSpec.model_validate(json.loads((root/'tests/orders/fixtures/options-journal.json').read_text())['spec'])
            spec=spec.model_copy(update={'basket_id':identity,'plan_version':2})
            plan=PlanVersion(plan_id='plan-'+identity,basket_id=identity,version=2,spec=spec,
                content_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),resource_version=1,status='CONFIRMED')
            await repo.create(CreateBasket(basket_id=identity,execution_target=target),identity,'create')
            try:
                async with sessions() as session:
                    await session.execute('INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash) VALUES (:id,:basket,2,:payload,:hash)',
                        dict(id=plan.plan_id,basket=identity,payload=wire(plan.model_dump(mode='json')),hash=digest(plan.model_dump(mode='json'))))
                    await session.execute("UPDATE option_local_basket SET current_plan_id=:plan,plan_version=2,status='READY' WHERE basket_id=:basket",dict(plan=plan.plan_id,basket=identity))
                    frozen=dict(round_id='old-'+identity,basket_id=identity,entry_request=dict(spec=dict(plan_version=1)))
                    await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,entry_counted,payload,payload_hash) VALUES (:id,:basket,'2026-10-05',1,'CLOSED',1,:payload,:hash)",
                        dict(id=frozen['round_id'],basket=identity,payload=wire(frozen),hash=digest(frozen)))
                assert (await repo.read(identity,identity))['current_round'] is None
                async with sessions() as session:
                    frozen=dict(round_id='new-'+identity,basket_id=identity,entry_request=dict(spec=dict(plan_version=2)))
                    await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,entry_counted,payload,payload_hash) VALUES (:id,:basket,'2026-10-05',2,'PREPARING',0,:payload,:hash)",
                        dict(id=frozen['round_id'],basket=identity,payload=wire(frozen),hash=digest(frozen)))
                current=(await repo.read(identity,identity))['current_round']
                assert current['state']=='PREPARING' and current['plan_version']==2 and current['round_no']==2
                assert current['entry_counted']==0
                async with sessions() as session:
                    await session.execute("UPDATE option_local_round SET state='BLOCKED' WHERE round_id=:id",dict(id=frozen['round_id']))
                assert (await repo.read(identity,identity))['current_round']['state']=='BLOCKED'
                with pytest.raises(OptionDomainError):
                    await repo.read(identity,'another-owner')
                async with sessions() as session:
                    await session.execute('UPDATE option_local_round SET payload_hash=:hash WHERE round_id=:id',dict(hash='f'*64,id=frozen['round_id']))
                with pytest.raises(OptionDomainError,match='integrity'):
                    await repo.read(identity,identity)
            finally:
                async with sessions() as session:
                    await session.execute('UPDATE option_local_basket SET current_plan_id=NULL WHERE basket_id=:id',dict(id=identity))
                    for table in ('option_local_round','option_local_plan','option_local_operation','option_local_basket'):
                        await session.execute(f'DELETE FROM {table} WHERE basket_id=:id',dict(id=identity))
                    for table in ('option_local_event','option_local_event_cursor'):
                        await session.execute(f'DELETE FROM {table} WHERE subject=:id',dict(id=identity))
    asyncio.run(scenario())
