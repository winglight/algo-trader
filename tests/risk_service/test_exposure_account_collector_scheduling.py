"""Failed background scopes back off; fresh financial observations are never cached."""
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.exposure_account_collector import ExposureAccountCollector


def fixture():
    rows=[dict(account_key='a',broker='provider_old',environment='PAPER',account_id='old-account',profile_id='old-profile',generation=1),
        dict(account_key='b',broker='provider_current',environment='LIVE',account_id='current-account',profile_id='current-profile',generation=2)]
    class Session:
        async def execute(self, sql, params):
            return SimpleNamespace(mappings=lambda:SimpleNamespace(all=lambda:[r for r in rows if r['account_key']>params['after']][:100]))
    @asynccontextmanager
    async def sessions(): yield Session()
    service=SimpleNamespace(account=object(),repository=SimpleNamespace(sessions=sessions))
    now=[0.0]
    collector=ExposureAccountCollector(service,clock=lambda:now[0])
    calls=[]
    failure=[True]
    async def collect(target):
        calls.append(target)
        if target.account_id=='old-account' and failure[0]:
            raise OptionDomainError('EXECUTION_TARGET_CHANGED','not the active connection')
    collector.collect=AsyncMock(side_effect=collect)
    return rows,service,collector,now,calls,failure


@pytest.mark.asyncio
async def test_inactive_scope_backoff_does_not_cache_or_delay_current_account_reads():
    rows,service,collector,now,calls,failure=fixture()
    before=deepcopy(rows)
    assert await collector.run_once()==1
    for i in range(1,30):
        now[0]=i
        assert await collector.run_once()==1
    assert sum(t.account_id=='old-account' for t in calls)==1
    assert sum(t.account_id=='current-account' for t in calls)==30
    assert rows==before
    now[0]=30
    failure[0]=False
    assert await collector.run_once()==2
    assert await collector.run_once()==2
    assert not collector._retries


@pytest.mark.asyncio
async def test_new_generation_and_replaced_discovery_client_retry_immediately():
    rows,service,collector,now,calls,failure=fixture()
    await collector.run_once()
    rows[0]['generation']=3
    await collector.run_once()
    assert [t.expected_generation for t in calls if t.account_id=='old-account']==[1,3]
    service.account=object()
    await collector.run_once()
    assert [t.expected_generation for t in calls if t.account_id=='old-account']==[1,3,3]


@pytest.mark.asyncio
async def test_transport_failures_use_bounded_retry_without_reusing_financial_results():
    rows,service,collector,now,calls,failure=fixture()
    async def unavailable(target):
        calls.append(target)
        raise OptionDomainError('ACCOUNT_EVIDENCE_TRANSPORT_UNAVAILABLE','unavailable',status=503)
    collector.collect=AsyncMock(side_effect=unavailable)
    for current,expected in [(0,2),(.5,2),(1,4),(2,4),(3,6),(6,6),(7,8),(14,8),(15,10)]:
        now[0]=current
        assert await collector.run_once()==0
        assert len(calls)==expected
    assert all(state[2]-now[0]<=30 for state in collector._retries.values())
