import asyncio
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.performance import LocalPerformance
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def test_financial_change_replays_all_pages_without_old_failure_or_backoff_starvation():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            target = ExecutionTarget(**scope.model_dump(), profile_id='profile', expected_generation=1)
            basket = scope.account_id
            sql = (ROOT/'data/algo_trader.sql').read_text().split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_END')[0]
            async with sessions() as session:
                for statement in sql.split(';'):
                    if statement.strip():
                        await session.execute(statement)
                await session.execute('INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash) VALUES (:id,:id,:key,:context,:hash)',
                    dict(id=basket, key=account_key(target), context=wire(target.model_dump(mode='json')), hash=digest(target.model_dump(mode='json'))))
                for index in range(102):
                    value = dict(entry_request=dict(context=target.model_dump(mode='json')), preparation={})
                    await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,payload,payload_hash) VALUES (:id,:basket,'2026-10-15',:n,'CLOSED',:payload,:hash)",
                        dict(id=f'{basket}-{index:03}', basket=basket, n=index+1, payload=wire(value), hash=digest(value)))
            projection = LocalPerformance(N(repository=LocalOptionsRepository(sessions)))
            visited = []
            async def refresh(identity, subject, *, token):
                visited.append(identity)
                if identity.endswith('-000'):
                    raise ConnectionError('First historical round is unavailable')
            projection.refresh = AsyncMock(side_effect=refresh)
            try:
                await projection.run_once(keys={'another-account'})
                assert not visited
                await projection.run_once(keys={account_key(target)})
                assert len(visited) == 102 and visited == sorted(visited)
                async with sessions() as session:
                    await session.execute('UPDATE option_local_performance SET next_attempt_at=UTC_TIMESTAMP(6)+INTERVAL 1 DAY WHERE basket_id=:id', dict(id=basket))
                visited.clear()
                await projection.run_once(keys={basket})
                assert len(visited) == 102, 'A new source fact must not be hidden behind an old timer backoff'
            finally:
                async with sessions() as session:
                    await session.execute('DELETE FROM option_local_performance WHERE basket_id=:id', dict(id=basket))
                    await session.execute('DELETE FROM option_local_round WHERE basket_id=:id', dict(id=basket))
                    await session.execute('DELETE FROM option_local_basket WHERE basket_id=:id', dict(id=basket))
    asyncio.run(scenario())
