import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import ExecutionTarget, PlanVersion
from ati_shared_sdk.common.options.schedule import entry_window
from src.options_service.controls import LocalControlRepository
from src.options_service.grants import DailyGrantRepository
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.trading_runtime import LocalTradingRuntime
from tests.risk_service.test_exposure_repository_mariadb import database
from tests.orders.test_options_groups_mariadb import inputs
from tests.orders.test_options_journal_push import until
from tests.options_change_fixture import MemoryChangeSignals
from tests.risk_service.test_options_runtime_events import Source

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


def test_pending_recovery_drains_over_one_hundred_rounds_and_uses_their_frozen_account():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            sql = (ROOT/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                block = sql.split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_END')[0]
                for statement in block.split(';'):
                    if statement.strip():
                        await session.execute(statement)
            target = ExecutionTarget(**scope.model_dump(), profile_id='current-profile', expected_generation=2)
            original = target.model_copy(update={'broker':'IBKR','profile_id':'historical-profile','expected_generation':1})
            identities = [f'{scope.account_id}-{index:03}' for index in range(103)]
            try:
                async with sessions() as session:
                    for identity in identities:
                        await session.execute("""INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash)
                            VALUES (:id,:owner,:key,:payload,:hash)""", dict(id=identity, owner=scope.account_id,
                            key=account_key(original), payload=wire(original.model_dump(mode='json')), hash=digest(original.model_dump(mode='json'))))
                        value = dict(entry_request=dict(context=target.model_dump(mode='json')))
                        await session.execute("""INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,active_basket_id,state,payload,payload_hash)
                            VALUES (:id,:id,'2026-10-15',1,:id,'PREPARING',:payload,:hash)""", dict(id=identity, payload=wire(value), hash=digest(value)))
                    identity = identities[-1]
                    await session.execute("""INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash)
                        VALUES (:id,:id,1,'{}',:hash)""", dict(id=identity,hash=digest({})))
                    grant = dict(evaluation_request=dict(context=target.model_dump(mode='json')))
                    await session.execute("""INSERT INTO option_local_grant (grant_id,basket_id,trade_date,plan_id,payload,payload_hash)
                        VALUES (:id,:id,'2026-10-15',:id,:payload,:hash)""", dict(id=identity, payload=wire(grant), hash=digest(grant)))
                    control = dict(request=dict(context=target.model_dump(mode='json')))
                    await session.execute("""INSERT INTO option_local_control (control_id,round_id,basket_id,payload,payload_hash)
                        VALUES (:id,:id,:id,:payload,:hash)""", dict(id=identity, payload=wire(control), hash=digest(control)))
                repository = LocalOptionsRepository(sessions)
                assert await repository.pending(keys={account_key(target)}) == identities
                assert await repository.pending(keys={account_key(original)}) == []
                assert await repository.pending(keys={identities[-1]}) == [identities[-1]]
                assert await DailyGrantRepository(repository).pending(keys={account_key(target)}) == [identities[-1]]
                assert await LocalControlRepository(repository).pending(keys={account_key(target)}) == [identities[-1]]
            finally:
                async with sessions() as session:
                    for identity in identities:
                        for table in ('option_local_control','option_local_grant','option_local_round','option_local_plan','option_local_basket'):
                            await session.execute(f'DELETE FROM {table} WHERE basket_id=:id', dict(id=identity))
    asyncio.run(scenario())


def test_durable_waiting_request_opens_native_subscriptions_and_releases_them_after_intake():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            sql = (ROOT/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                block = sql.split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_BEGIN')[1].split('-- ATI_OPTIONS_V9_LOCAL_ORCHESTRATION_END')[0]
                for statement in block.split(';'):
                    if statement.strip(): await session.execute(statement)
            target = ExecutionTarget(**scope.model_dump(), profile_id='current-profile', expected_generation=2)
            spec, _ = inputs(target)
            now = entry_window(spec, spec.entry_policy.trade_date)[0]+timedelta(seconds=1)
            request = OptionEntryRequest(context=target, spec=spec, command_id='opening', round_id=scope.account_id,
                order_group_id='group', intent_id='intent')
            plan = PlanVersion(plan_id=scope.account_id, basket_id=spec.basket_id, version=spec.plan_version,
                spec=spec, content_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')), resource_version=1, status='CONFIRMED')
            repository = LocalOptionsRepository(sessions)
            repository.events.signals = MemoryChangeSignals()
            quotes = Source()
            bindings = [BrokerOptionBinding(adapter_id='fixture', adapter_version='1', environment='paper', account_scope=target.account_id,
                canonical_id=leg.contract.contract_id, broker_contract_id=frozen.provider_contract_id, local_symbol=frozen.local_symbol,
                exchange=frozen.exchange, qualified_at=utc_string(now), metadata_version='1') for leg, frozen in zip(spec.legs,spec.bindings)]
            market = N(resolve=AsyncMock(return_value=N(results=[N(canonical_id=b.canonical_id,binding=b,status='EXACT') for b in bindings])),
                capabilities=AsyncMock(return_value={'feeds':['INDICATIVE'],'default_feed':'INDICATIVE'}),
                stream_quotes=AsyncMock(return_value=quotes),snapshot=AsyncMock())
            actor = LocalTradingRuntime(N(repository=repository, imports=None, proposals=N(market=market), market_pubsub=object()), clock=lambda:now)
            try:
                async with sessions() as session:
                    target_wire = target.model_dump(mode='json')
                    await session.execute("""INSERT INTO option_local_basket (basket_id,subject,account_key,context,context_hash,status)
                        VALUES (:id,:subject,:key,:payload,:hash,'READY')""", dict(id=spec.basket_id,subject=scope.account_id,key=scope.key,payload=wire(target_wire),hash=digest(target_wire)))
                    value = plan.model_dump(mode='json')
                    await session.execute('INSERT INTO option_local_plan (plan_id,basket_id,version,payload,payload_hash) VALUES (:id,:basket,:version,:payload,:hash)',
                        dict(id=plan.plan_id,basket=spec.basket_id,version=plan.version,payload=wire(value),hash=digest(value)))
                    await session.execute('UPDATE option_local_basket SET current_plan_id=:plan WHERE basket_id=:id',dict(plan=plan.plan_id,id=spec.basket_id))
                    value = dict(entry_request=request.model_dump(mode='json'),grant=dict(trade_date=spec.entry_policy.trade_date))
                    await session.execute("""INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,payload,payload_hash)
                        VALUES (:id,:basket,:day,1,'PREPARING',:payload,:hash)""", dict(id=scope.account_id,basket=spec.basket_id,day=spec.entry_policy.trade_date,payload=wire(value),hash=digest(value)))
                await actor.sync()
                await until(lambda:market.stream_quotes.await_count==1)
                for leg in spec.legs:
                    quotes.queue.put_nowait(N(canonical_id=leg.contract.contract_id,quote_at=utc_string(now)))
                await until(lambda:bool(repository.events.signals.events))
                assert set(repository.events.signals.events)=={('options.trading',spec.basket_id)}
                market.snapshot.assert_not_awaited()
                async with sessions() as session:
                    await session.execute("UPDATE option_local_round SET state='OPEN_ACCEPTED' WHERE round_id=:id",dict(id=scope.account_id))
                await actor.sync()
                assert not actor.monitors and not actor.timers and quotes.closed
            finally:
                await actor.close()
                async with sessions() as session:
                    await session.execute('DELETE FROM option_local_round WHERE round_id=:id',dict(id=scope.account_id))
                    await session.execute('UPDATE option_local_basket SET current_plan_id=NULL WHERE basket_id=:id',dict(id=spec.basket_id))
                    await session.execute('DELETE FROM option_local_plan WHERE plan_id=:id',dict(id=plan.plan_id))
                    await session.execute('DELETE FROM option_local_basket WHERE basket_id=:id',dict(id=spec.basket_id))
    asyncio.run(scenario())
