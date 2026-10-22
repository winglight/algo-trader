import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_unaccepted_close import prove
from tests.orders.test_options_groups_mariadb import database, inputs, closing, prepare, rehash

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('case', ['absent', 'admitted', 'native_attempt', 'unexpired', 'wrong_authority'])
def test_expired_close_absence_requires_both_intake_and_native_ledger_absence(case):
    async def scenario():
        async with database() as (repo, _, sessions, target):
            spec, opening = inputs(target)
            command, _ = closing(opening, target)
            wire = command.model_dump(mode='json')
            wire['expires_at'] = utc_string(datetime.now(timezone.utc)+timedelta(seconds=30 if case=='unexpired' else -1))
            if case == 'admitted':
                await prepare(repo, sessions, spec, opening)
                wire['order_group']['order_group_id'] = opening.order_group.order_group_id
            command = rehash(wire)
            sql = (Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            table = re.search(r'CREATE TABLE IF NOT EXISTS broker_option_dispatch \([\s\S]*?\n\) ENGINE=[^;]+;', sql).group()
            async with sessions() as session:
                await session.execute(table)
                if case == 'native_attempt':
                    await session.execute("""INSERT INTO broker_option_dispatch
                        (account_key,group_id,command_id,client_order_id,command_hash,request_payload,native_payload,approval_payload,phase,created_at,updated_at)
                        VALUES (:key,:id,'fixture','fixture',:hash,'{}','{}','{}','UNKNOWN',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))""",
                        dict(key=account_key(target), id=command.order_group.order_group_id, hash=command.payload_hash))
            service = N(repository=repo, risk=N(get=AsyncMock(return_value=N(close_authorization=N(
                command=opening if case=='wrong_authority' else command)))))
            try:
                if case == 'absent':
                    proof = await prove(service, command)
                    assert proof.original == command and proof.kind == 'EXPIRED_CLOSE_NOT_ACCEPTED'
                    assert (await prove(service, command)).original == command
                else:
                    with pytest.raises(OptionDomainError, match='CLOSE_PERMIT_MISMATCH' if case=='wrong_authority' else 'ORDER_MAY_HAVE_BEEN_SENT'):
                        await prove(service, command)
            finally:
                async with sessions() as session:
                    await session.execute('DELETE FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id',
                        dict(key=account_key(target), id=command.order_group.order_group_id))
    asyncio.run(scenario())
