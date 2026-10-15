"""Display quota uses the same durable occupancy as start; never grants admission."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.application import CreateBasket
from src.options_service.repository import LocalOptionsRepository
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark = pytest.mark.integration


def test_round_occupancy_counts_used_and_reserved_across_plans_in_new_york():
    async def scenario():
        async with database() as (_, scope, clock, sessions):
            source = (Path(__file__).resolve().parents[2] / 'data/algo_trader.sql').read_text()
            async with sessions() as session:
                for name in ('LOCAL_ORCHESTRATION', 'LOCAL_IMPORTS'):
                    block = source.split('-- ATI_OPTIONS_V9_' + name + '_BEGIN')[1].split('-- ATI_OPTIONS_V9_' + name + '_END')[0]
                    block = '\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--'))
                    for sql in block.split(';'):
                        if sql.strip():
                            await session.execute(sql)
            repo = LocalOptionsRepository(sessions)
            async def now(session):
                return clock[0]
            repo.now = now
            target = ExecutionTarget(**scope.model_dump(), profile_id='profile', expected_generation=7)
            basket_id = scope.account_id
            other_id = basket_id + '-other'
            # After DST ends, 04:30 UTC is still the previous New York date.
            clock[0] = datetime(2026, 11, 2, 4, 30, tzinfo=timezone.utc)
            try:
                for identity in (basket_id, other_id):
                    await repo.create(CreateBasket(basket_id=identity, execution_target=target), basket_id, identity)
                empty = (await repo.read(basket_id, basket_id))['round_occupancy']
                assert empty == dict(trade_date='2026-11-01', as_of='2026-11-02T04:30:00Z', used=0, reserved=0, daily_used=0, daily_reserved=0)
                async with sessions() as session:
                    for number, day, counted, active in [(1, '2026-10-31', 1, None), (2, '2026-11-01', 1, None), (3, '2026-11-01', 0, None), (4, '2026-11-01', 0, basket_id)]:
                        await session.execute('''INSERT INTO option_local_round
                            (round_id,basket_id,trade_date,round_no,entry_counted,active_basket_id,payload,payload_hash)
                            VALUES (:round,:basket,:day,:number,:counted,:active,'{}',:hash)''',
                            dict(round=basket_id+str(number), basket=basket_id, day=day, number=number, counted=counted, active=active, hash=digest({})))
                occupancy = (await repo.read(basket_id, basket_id))['round_occupancy']
                assert [occupancy[k] for k in ('used','reserved','daily_used','daily_reserved')] == [2,1,1,1]
                assert (await repo.read(other_id, basket_id))['round_occupancy']['used'] == 0
                with pytest.raises(OptionDomainError, match='Basket was not found'):
                    await repo.read(basket_id, 'another-owner')
                async with sessions() as session:
                    await session.execute('UPDATE option_local_round SET entry_counted=1 WHERE round_id=:id', {'id':basket_id+'4'})
                counted = (await repo.read(basket_id,basket_id))['round_occupancy']
                assert [counted[k] for k in ('used','reserved','daily_used','daily_reserved')] == [3,0,2,0], 'An active counted entry must not also reserve quota'
                clock[0] = datetime(2026,11,2,5,1,tzinfo=timezone.utc)
                tomorrow = (await repo.read(basket_id,basket_id))['round_occupancy']
                assert tomorrow['trade_date'] == '2026-11-02'
                assert tomorrow['used'] == 3 and tomorrow['daily_used'] == 0
            finally:
                async with sessions() as session:
                    for table in ('option_local_round','option_local_operation','option_local_basket'):
                        await session.execute(f'DELETE FROM {table} WHERE basket_id IN (:id,:other)',dict(id=basket_id,other=other_id))
                    for table in ('option_local_event','option_local_event_cursor'):
                        await session.execute(f'DELETE FROM {table} WHERE subject=:subject',dict(subject=basket_id))
    asyncio.run(scenario())
