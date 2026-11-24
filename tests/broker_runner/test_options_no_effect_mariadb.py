"""Isolated real transactions: no-effect proofs never erase native attempts."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchNoEffect
from src.broker_runner.option_dispatch import OptionDispatchRepository
from src.orders.options_dispatch import OptionGroupDispatchRepository
from tests.broker_runner.test_options_no_effect_recovery import fixture
from tests.orders.test_options_groups_mariadb import database, inputs, prepare, rehash, record

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('case', ['fenced', 'unknown', 'tampered', 'filled', 'unverified'])
def test_expired_dispatch_requires_durable_exact_proof_and_no_financial_effects(case):
    async def scenario():
        target = ExecutionTarget(account_id='proof-'+uuid4().hex, broker='IBKR', environment='PAPER', profile_id='fixture', expected_generation=1)
        async with database(target) as (repo, fills, sessions, _):
            spec, command = inputs(target)
            wire = command.model_dump(mode='json')
            wire['expires_at'] = utc_string(datetime.now(timezone.utc)+timedelta(seconds=2))
            command = rehash(wire)
            _, native, _, source, _ = fixture(target, opening_only=True)
            native = replace(native, valid_until=command.expires_at)
            await prepare(repo, sessions, spec, command, adapter_id='ibkr_paper')
            runner = OptionDispatchRepository(sessions)
            await runner.ensure_schema()
            params = dict(key=account_key(target), id=command.order_group.order_group_id,
                command=command.order_group.command_id, client=native.client_order_id, hash=command.payload_hash,
                request=canonical_bytes(command.model_dump(mode='json')).decode(),
                native=canonical_bytes(dataclass_to_payload(native)).decode(), prepared=source['prepared_native_payload'], prepared_hash=source['prepared_native_hash'])
            try:
                snapshot_hash = None
                async with sessions() as session:
                    await session.execute("""INSERT INTO broker_option_dispatch
                        (account_key,group_id,command_id,client_order_id,command_hash,request_payload,native_payload,approval_payload,phase,prepared_native_payload,prepared_native_hash,created_at,updated_at)
                        VALUES (:key,:id,:command,:client,:hash,:request,:native,'{}','UNKNOWN',:prepared,:prepared_hash,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""", params)
                    await session.execute("UPDATE option_order_group SET status='SUBMISSION_UNKNOWN',admission_phase='AUTHORIZED' WHERE group_id=:id",params)
                if case != 'unknown':
                    assert await runner.no_effect(command, 'RUNNER_UNCONSUMED_GATE_V1', {'gate_consumed': False})
                    assert await runner.no_effect(command, 'RUNNER_UNCONSUMED_GATE_V1', {'gate_consumed': False})
                    with pytest.raises(OptionDispatchNoEffect,match='OPTION_DISPATCH_NOT_STARTED') as captured:
                        await runner.receipt(command)
                    if case != 'unverified':
                        snapshot_hash = captured.value.snapshot_hash
                if case == 'tampered':
                    async with sessions() as session:
                        await session.execute("UPDATE broker_option_no_effect SET proof_hash=:bad WHERE account_key=:key AND group_id=:id",dict(params,bad='0'*64))
                if case == 'filled':
                    await record(repo,fills,target,command)
                await asyncio.sleep(2.1)
                dispatch = OptionGroupDispatchRepository(sessions)
                if case == 'fenced':
                    assert await dispatch.expire_not_started(command, no_effect_snapshot_hash=snapshot_hash)
                    state = await repo.details(target,command.order_group.order_group_id)
                    assert state['order_group']['status']=='PENDING' and state['admission_phase']=='PENDING'
                else:
                    with pytest.raises(OptionDomainError):
                        await dispatch.expire_not_started(command, no_effect_snapshot_hash=snapshot_hash)
                async with sessions() as session:
                    stored=(await session.execute('SELECT phase,receipt_payload,prepared_native_hash FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id',params)).mappings().one()
                    assert stored['phase']=='UNKNOWN' and stored['receipt_payload'] is None
                    assert stored['prepared_native_hash']==source['prepared_native_hash']
            finally:
                async with sessions() as session:
                    await session.execute('DELETE FROM broker_option_no_effect WHERE account_key=:key',params)
                    await session.execute('DELETE FROM broker_option_dispatch WHERE account_key=:key',params)
    asyncio.run(scenario())
