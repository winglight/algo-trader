"""Narrow reports retain full-byte integrity and the original embedded identity."""
import asyncio
from datetime import date
from pathlib import Path
import pytest
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, performance_page
from src.options_service.repository import LocalOptionsRepository, wire
from tests.options.test_performance_grouping import record, NOW
from tests.risk_service.test_exposure_repository_mariadb import database


@pytest.mark.integration
def test_projected_report_preserves_identity_and_full_record_hash():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            owner, basket = scope.account_id, scope.account_id
            identity = digest([owner, 'round'])
            value = record(identity, basket)
            frozen = strict_json_loads(value['round_payload'])
            frozen['unused_broker_observation'] = 'x' * 200000
            source = strict_json_loads(value['origin_payload'])
            source['subject'] = owner
            target = frozen['entry_request']['context']
            schema = (Path(__file__).resolve().parents[2] / 'data/algo_trader.sql').read_text()
            async with sessions() as session:
                for block in ('LOCAL_ORCHESTRATION', 'LOCAL_IMPORTS'):
                    sql = schema.split('-- ATI_OPTIONS_V9_'+block+'_BEGIN')[1].split('-- ATI_OPTIONS_V9_'+block+'_END')[0]
                    for statement in sql.split(';'):
                        if statement.strip():
                            await session.execute(statement)
                await session.execute('INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash) VALUES (:id,:owner,:id,:context,:hash)',
                    dict(id=basket, owner=owner, context=wire(target), hash=digest(target)))
                await session.execute('INSERT INTO option_local_origin (source_key,basket_id,payload,payload_hash) VALUES (:id,:id,:payload,:hash)',
                    dict(id=basket, payload=wire(source), hash=digest(source)))
                await session.execute("INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,resource_version,payload,payload_hash) VALUES (:id,:basket,'2026-10-22',1,'CLOSED',1,:payload,:hash)",
                    dict(id=identity, basket=basket, payload=wire(frozen), hash=digest(frozen)))
                await session.execute('INSERT INTO option_local_performance (round_id,basket_id,revision,payload,payload_hash,observed_at,source_as_of) VALUES (:id,:basket,1,:payload,:hash,:now,:now)',
                    dict(id=identity, basket=basket, payload=value['payload'], hash=value['payload_hash'], now=NOW.replace(tzinfo=None)))
            repo = LocalOptionsRepository(sessions)
            try:
                result = await performance_page(repo, owner, PerformanceQuery(view='structures'))
                assert result['summary']['closed_rounds'] == 1
                # Entry trade_date is distinct from expiry and close-date report ranges.
                same = await performance_page(repo, owner, PerformanceQuery(view='rounds',trade_date=date(2026,10,22)))
                assert len(same['items'])==1 and same['items'][0]['trade_date']=='2026-10-22'
                other = await performance_page(repo, owner, PerformanceQuery(view='rounds',trade_date=date(2026,10,23)))
                assert not other['items'] and other['pending_projection_rounds']==0

                assert 'unused_broker_observation' not in wire(result)
                for changed, expected in [({**frozen, 'round_id': 'another-round'}, 'PERFORMANCE_SCOPE_INVALID'), (frozen, 'LOCAL_STATE_CONFLICT')]:
                    async with sessions() as session:
                        await session.execute('UPDATE option_local_round SET payload=:payload,payload_hash=:hash WHERE round_id=:id',
                            dict(id=identity, payload=wire(changed), hash=digest(changed) if expected != 'LOCAL_STATE_CONFLICT' else 'f'*64))
                    with pytest.raises(OptionDomainError) as caught:
                        await performance_page(repo, owner, PerformanceQuery(view='structures'))
                    assert caught.value.code == expected
            finally:
                async with sessions() as session:
                    for table in ('option_local_performance','option_local_round','option_local_origin','option_local_basket'):
                        await session.execute(f'DELETE FROM {table} WHERE basket_id=:id', dict(id=basket))
    asyncio.run(scenario())
