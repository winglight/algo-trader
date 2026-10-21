"""Real transactions: never erase a native attempt or a fill during reconnect."""
import asyncio
import re
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_expired_unsent import retire
from tests.orders.test_options_groups_mariadb import database,inputs,prepare,rehash,record

pytestmark=pytest.mark.integration


@pytest.mark.parametrize('case',['clean','previously_expired','native_attempt','fill','unexpired'])
def test_only_expired_original_without_any_native_attempt_can_retire(case):
    async def scenario():
        async with database() as (repo,fills,sessions,target):
            spec,command=inputs(target)
            wire=command.model_dump(mode='json')
            wire['expires_at']=utc_string(datetime.now(timezone.utc)+timedelta(seconds=3 if case!='unexpired' else 60))
            command=rehash(wire)
            await prepare(repo,sessions,spec,command)
            sql=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            block=re.search(r'CREATE TABLE IF NOT EXISTS broker_option_dispatch \([\s\S]*?\n\) ENGINE=[^;]+;',sql).group()
            async with sessions() as session:
                await session.execute('ALTER TABLE option_order_group ADD COLUMN IF NOT EXISTS dispatch_receipt JSON NULL, ADD COLUMN IF NOT EXISTS dispatch_receipt_hash CHAR(64) NULL')
                for statement in '\n'.join(l for l in block.splitlines() if not l.lstrip().startswith('--')).split(';'):
                    if statement.strip():await session.execute(statement)
                await session.execute("UPDATE option_order_group SET status='SUBMISSION_UNKNOWN',admission_phase='AUTHORIZED' WHERE group_id=:id",dict(id=command.order_group.order_group_id))
                if case=='previously_expired':
                    from src.orders.options_ownership import group_event
                    from src.orders.options_store import row
                    state=await row(session,'SELECT * FROM option_order_group WHERE group_id=:id',dict(id=command.order_group.order_group_id))
                    await group_event(session,state,'EXPIRED_BEFORE_NATIVE_ATTEMPT',dict(command_hash=command.payload_hash,expires_at=command.expires_at))
                if case=='native_attempt':
                    await session.execute("""INSERT INTO broker_option_dispatch
                        (account_key,group_id,command_id,client_order_id,command_hash,request_payload,native_payload,approval_payload,phase,created_at,updated_at)
                        SELECT account_key,group_id,:command,:client,payload_hash,request,'{}','{}','UNKNOWN',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6)
                        FROM option_order_group WHERE group_id=:id""",dict(id=command.order_group.order_group_id,command=command.order_group.command_id,client='fixture-native-ref'))
            if case=='fill':await record(repo,fills,target,command)
            details=N(entry_authorization=N(command=command),session=N(guardian_owner='guardian',guardian_epoch=1))
            service=N(repository=repo,risk=N(get=AsyncMock(return_value=details)))
            if case!='unexpired':await asyncio.sleep(3.1)
            if case in {'clean','previously_expired'}:
                proof=await retire(service,command)
                assert proof.original==command and proof.issuer=='risk'
                state=await repo.details(target,command.order_group.order_group_id)
                assert state['order_group']['status']=='CANCELED' and state['admission_phase']=='ABORTED'
                assert await retire(service,command)==proof
            else:
                with pytest.raises(OptionDomainError,match='ORDER_MAY_HAVE_BEEN_SENT'):
                    await retire(service,command)
                state=await repo.details(target,command.order_group.order_group_id)
                assert state['admission_phase']=='AUTHORIZED'
            async with sessions() as session:
                await session.execute('DELETE FROM broker_option_dispatch WHERE group_id=:id',dict(id=command.order_group.order_group_id))
    asyncio.run(scenario())
