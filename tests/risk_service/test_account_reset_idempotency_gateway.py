"""Real Gateway -> SDK -> Risk routes -> Redis WATCH/MULTI command semantics.

Uses fakeredis' Redis-compatible transaction implementation, not a live server.
"""
from uuid import uuid4
from types import SimpleNamespace
import asyncio
import httpx
import pytest
import fakeredis.aioredis
from test_legacy_halt_gateway_contract import build_roundtrip, broker_runtime


async def transaction_roundtrip(monkeypatch):
    app,sdk,manager,engine,scope,calls=await build_roundtrip(monkeypatch)
    redis=fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.mset(manager.client.values)
    manager.client=redis
    return app,sdk,manager,engine,scope,calls


@pytest.mark.asyncio
async def test_normal_clear_forwards_scope_and_state_hash_through_both_proxy_layers(monkeypatch):
    app,sdk,manager,engine,scope,calls=await transaction_roundtrip(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as client:
        before=await manager.client.get(f'risk:global:halt:daily_active:{scope}')
        wrong=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical','expected_scope_hash':'wrong','reset_request_id':str(uuid4())})
        assert wrong.status_code==409
        assert await manager.client.get(f'risk:global:halt:daily_active:{scope}')==before
        diagnostics=(await client.get('/risk/global-halt/diagnostics',params={'broker_account_id':'logical'})).json()
        assert diagnostics['haltStateHash']
        changed=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical','expected_scope_hash':scope,
            'expected_halt_state_hash':'stale-event','reset_request_id':str(uuid4())})
        assert changed.status_code==409
        result=(await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical','expected_scope_hash':scope,
            'expected_halt_state_hash':diagnostics['haltStateHash'],'reset_request_id':str(uuid4())})).json()
        assert result['cleared'] is True and result['targetChanged'] is False
        assert result['resetScopeHash']==scope and result['resetRequestId']
        assert result['replayed'] is False and result['haltStateHash']
    await sdk.aclose(); await manager.client.aclose()


@pytest.mark.asyncio
async def test_lost_response_retry_does_not_clear_new_risk_event(monkeypatch):
    app,sdk,manager,engine,scope,calls=await transaction_roundtrip(monkeypatch)
    request_id=str(uuid4())
    params={'broker_account_id':'logical','reset_request_id':request_id,'expected_scope_hash':scope}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as client:
        first=await client.post('/risk/global-halt/clear',params=params)
        assert first.json()['cleared'] is True
        # Simulate first response being lost to the caller, followed by real risk.
        await engine._cache.set_daily_halt(True)
        await engine._cache.save_halt_snapshot({'captured_at':'new-event','reason':'new genuine risk'})
        duplicate=await client.post('/risk/global-halt/clear',params=params)
        assert duplicate.json()['replayed'] is True
        assert duplicate.json()['cleared'] is False
        assert duplicate.json()['currentAccountRiskStillApplies'] is True
        assert await manager.client.get(f'risk:global:halt:daily_active:{scope}')=='1'
    await sdk.aclose(); await manager.client.aclose()


@pytest.mark.asyncio
async def test_concurrent_same_request_has_single_reset_and_durable_receipt(monkeypatch):
    app,sdk,manager,engine,scope,calls=await transaction_roundtrip(monkeypatch)
    params={'broker_account_id':'logical','reset_request_id':str(uuid4())}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as client:
        results=await asyncio.gather(*[client.post('/risk/global-halt/clear',params=params) for _ in range(2)])
        assert all(r.status_code==200 for r in results)
        assert sorted(r.json()['replayed'] for r in results)==[False,True]
    await sdk.aclose(); await manager.client.aclose()


@pytest.mark.asyncio
async def test_inactive_same_profile_account_can_reset_but_unrelated_cannot(monkeypatch):
    app,sdk,manager,engine,scope,calls=await transaction_roundtrip(monkeypatch)
    async def profiles(): return {'profiles':[{'current_broker_account_id':'other-current','accounts':[{'id':'logical'},{'id':'other-current'}]}]}
    monkeypatch.setattr(broker_runtime,'_orchestrator',lambda request:SimpleNamespace(profiles=profiles))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as client:
        assert (await client.post('/risk/global-halt/clear',params={'broker_account_id':'unrelated','reset_request_id':str(uuid4())})).status_code==404
        result=await client.post('/risk/global-halt/clear',params={'broker_account_id':'logical','reset_request_id':str(uuid4())})
        assert result.status_code==200 and result.json()['cleared'] is True
    await sdk.aclose(); await manager.client.aclose()

@pytest.mark.asyncio
async def test_stale_halt_state_cannot_clear_new_event_through_gateway(monkeypatch):
    app,sdk,manager,engine,scope,calls=await transaction_roundtrip(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://gateway') as client:
        confirmed_hash=await engine._cache.halt_state_hash()
        await engine._cache.save_halt_snapshot({'captured_at':'later','reason':'new-event'})
        result=await client.post('/risk/global-halt/clear',params={
            'broker_account_id':'logical','expected_scope_hash':scope,
            'expected_halt_state_hash':confirmed_hash,'reset_request_id':str(uuid4())})
        assert result.status_code == 409
        assert await manager.client.get(f'risk:global:halt:daily_active:{scope}') == '1'
    await sdk.aclose(); await manager.client.aclose()
