import asyncio
from datetime import datetime,timezone
from types import SimpleNamespace
import pytest
from src.account.service import AccountDataService,AccountSnapshot,AccountDataUnavailable
from src.account.config import AccountServiceSettings
from ati_shared_sdk.common.broker.dto import AccountSummaryItem,PositionItem


def position(account,quantity):
    return PositionItem(account=account,contract_id=1,symbol='MES',sec_type='FUT',exchange='CME',currency='USD',position=quantity,avg_cost=5000)


async def fixture(*,slow=False,foreign=False):
    service=AccountDataService(AccountServiceSettings(snapshot_timeout=.1,allow_degraded_mode=False),ib_client_factory=None)
    old=AccountSnapshot.from_summary([AccountSummaryItem('P','NetLiquidation','100','USD')])
    old_positions=tuple(service._build_position_snapshots([position('P',1)],updated_at=datetime.now(timezone.utc)))
    await service._cache.update(old,old_positions)
    service._account_snapshots_by_id['P']=old
    service._positions_by_account['P']=old_positions
    service._latest_pnl={'RealizedPnL':99}
    async def summary(): return [AccountSummaryItem('L','NetLiquidation','200','USD')]
    async def positions():
        if slow: await asyncio.sleep(1)
        return [position('P' if foreign else 'L',2)]
    async def pnl(*args,**kwargs): return None
    service._ib_client=SimpleNamespace(get_account_summary=summary,get_positions=positions,get_account_pnl=pnl)
    return service,old,old_positions


@pytest.mark.asyncio
async def test_connection_change_does_not_inherit_old_pnl_or_flatten_old_account_history():
    service,old,old_positions=await fixture()
    account,positions=await service.refresh()
    assert account.account=='L' and account.metrics['NetLiquidation']==200
    assert 'RealizedPnL' not in account.metrics
    assert len(positions)==1 and positions[0].account=='L' and positions[0].position==2
    assert service._positions_by_account['P']==old_positions
    assert service._account_snapshots_by_id['P'] is old
    await service._handle_ib_position_update([position('P',1)])
    cached,cached_positions=await service._cache.get()
    assert cached.account=='L' and cached_positions[0].position==2


@pytest.mark.asyncio
@pytest.mark.parametrize('slow,foreign',[(True,False),(False,True)])
async def test_new_account_needs_its_actual_positions_not_old_cache(slow,foreign):
    service,old,old_positions=await fixture(slow=slow,foreign=foreign)
    with pytest.raises(AccountDataUnavailable,match='positions|different connections'):
        await service.refresh()
    cached,cached_positions=await service._cache.get()
    assert cached.account=='P' and cached_positions==old_positions
    assert not service._latest_pnl

@pytest.mark.asyncio
@pytest.mark.parametrize('empty_positions', [False, True])
async def test_summary_timeout_never_reassigns_or_flattens_previous_account(empty_positions):
    import asyncio
    service, old, old_positions = await fixture()
    async def slow_summary():
        await asyncio.sleep(1)
        return []
    service._ib_client.get_account_summary = slow_summary
    if empty_positions:
        async def empty():
            return []
        service._ib_client.get_positions = empty
    service._current_connection_accounts = {'P'}
    with pytest.raises(AccountDataUnavailable, match='identity is unavailable'):
        await service.refresh()
    assert service._positions_by_account['P'] == old_positions
    assert service._account_snapshots_by_id['P'] == old
