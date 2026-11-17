"""Real SQL checks for option-only capacity; all accounts and holdings synthetic."""
import asyncio
from decimal import Decimal
from datetime import timedelta

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from tests.risk_service.test_exposure_repository_mariadb import database, request, snapshot

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('foreign_owner', ['LEGACY','MANUAL'])
def test_foreign_stock_strategy_and_orders_never_consume_option_capacity(foreign_owner):
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            foreign = await repo.reserve(request(scope,owner=foreign_owner,owner_id='ordinary-stock-strategy',
                required_bp_cash='90',required_cash='900',incremental_risk_cash='90'))
            # A historical ordinary baseline cannot consume the option budget.
            await repo.install_snapshot(snapshot(scope,clock[0],snapshot_id='current',open_risk_cash='90'))
            first = await repo.reserve(request(scope,snapshot_id='current',required_bp_cash='70',required_cash='900',incremental_risk_cash='90'))
            assert first['owner_domain']=='OPTIONS'
            # Its own remaining option BP/risk still limits the next option.
            with pytest.raises(OptionDomainError) as error:
                await repo.reserve(request(scope,snapshot_id='current',required_bp_cash='31',required_cash='0',incremental_risk_cash='1'))
            assert error.value.code=='ACCOUNT_BP_EXCEEDED'
            async with sessions() as session:
                actual = await repo._row(session,'SELECT * FROM account_exposure_claims WHERE reservation_id=:id',{'id':foreign['reservation_id']})
                assert actual['status']=='HELD' and actual['remaining_bp_cash']==Decimal('90')
    asyncio.run(scenario())


def test_option_request_does_not_expire_or_rewrite_foreign_pending_order():
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            foreign = await repo.reserve(request(scope,owner='LEGACY'))
            async with sessions() as session:
                await session.execute('UPDATE account_exposure_claims SET expires_at=:expired WHERE reservation_id=:id',
                    {'expired':(clock[0]-timedelta(seconds=1)).replace(tzinfo=None),'id':foreign['reservation_id']})
            await repo.reserve(request(scope))
            assert (await repo.get(scope,foreign['reservation_id']))['status']=='HELD'
    asyncio.run(scenario())


def test_native_available_cash_and_option_loss_limits_are_still_enforced():
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            await repo.install_snapshot(snapshot(scope,clock[0],snapshot_id='low-cash',cash_available='10',open_risk_cash='9000'))
            with pytest.raises(OptionDomainError,match='ACCOUNT_CASH_EXCEEDED'):
                await repo.reserve(request(scope,snapshot_id='low-cash',required_cash='11'))
            with pytest.raises(OptionDomainError,match='ACCOUNT_RISK_EXCEEDED'):
                await repo.reserve(request(scope,snapshot_id='low-cash',required_cash='0',incremental_risk_cash='101'))
    asyncio.run(scenario())
