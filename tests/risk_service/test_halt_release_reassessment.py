"""Manual release survives identical observations, HTTP reload and Risk restart."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from test_account_identity_scope import snapshot
from test_legacy_halt_gateway_contract import build_roundtrip


class History:
    def __init__(self):
        self.items = [self.loss(index) for index in (3, 2, 1)]

    @staticmethod
    def loss(index):
        return {"id": index, "status": "Filled", "filled_quantity": 1, "realized_pnl": -10}

    async def list_orders(self, params):
        start = (params['page'] - 1) * params['page_size']
        return {"items": self.items[start:start + params['page_size']],
                "account_scope": {"schemaVersion": "account-order-history.v1",
                    **{key: params[key] for key in ("adapter_id", "broker_account_id", "account_fingerprint")}}}


def notifications(engine):
    return [call.args[1] for call in engine._pubsub.publish.await_args_list
            if call.args[0] == 'notifications']


async def setup_halt(monkeypatch):
    app, sdk, manager, engine, scope, _ = await build_roundtrip(monkeypatch)
    history = History()
    engine._orders_client = history
    engine._pubsub = SimpleNamespace(publish=AsyncMock())
    await engine._cache.set_daily_halt(False)
    await engine._evaluate_loss_streak_trades()
    assert await engine._cache.is_daily_halt()
    assert len(notifications(engine)) == 1
    return app, sdk, manager, engine, scope, history


async def release(client, *, with_id=True):
    params = {'broker_account_id': 'logical'}
    if with_id:
        diagnostics = (await client.get('/risk/global-halt/diagnostics', params=params)).json()
        params.update(reset_request_id=str(uuid4()), expected_halt_state_hash=diagnostics['haltStateHash'])
    result = await client.post('/risk/global-halt/clear', params=params)
    assert result.status_code == 200, result.text
    assert result.json()['cleared'] is True


async def expire_release(engine):
    release = await engine._cache.load_halt_release()
    reset = datetime.now(timezone.utc) - timedelta(hours=25)
    release.update(resetAt=reset.isoformat(), releaseUntil=(reset + timedelta(hours=24)).isoformat())
    await (await engine._cache._client()).set(await engine._cache._key('risk:global:halt:release_baseline'), json.dumps(release))
    await engine._expire_halt_release(await engine._cache.active_scope(), release)


@pytest.mark.asyncio
@pytest.mark.parametrize('with_id', [True, False])
async def test_same_three_losses_do_not_rehalt_after_release_reload_or_restart(monkeypatch, with_id):
    app, sdk, manager, engine, scope, history = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client, with_id=with_id)
            for _ in range(3):
                await engine._update_drawdown_from_account_snapshot(snapshot('synthetic-live', 100))
                await engine._evaluate_loss_streak_trades()
                status = await client.get('/risk/global-status', params={'broker_account_id': 'logical'})
                assert status.json()['daily_halt'] is False
                assert status.json()['loss_streak_trades'] == 3, 'retain the actual financial history'
            assert len(notifications(engine)) == 1, 'no duplicate global halt notification'
            restarted = type(engine)(engine._settings, manager, engine._pubsub, history)
            restarted._orders_client, restarted._pubsub = history, engine._pubsub
            await restarted._update_drawdown_from_account_snapshot(snapshot('synthetic-live', 100))
            await restarted._evaluate_loss_streak_trades()
            assert not await restarted._cache.is_daily_halt()
            assert len(notifications(engine)) == 1
            history.items.insert(0, History.loss(4))
            await restarted._evaluate_loss_streak_trades()
            assert not await restarted._cache.is_daily_halt(), 'new losses remain released for 24 hours'
            await expire_release(restarted)
            assert await restarted._cache.is_daily_halt(), 'unchanged limits resume after expiry'
            assert len(notifications(engine)) == 2
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_new_loss_sequence_waits_for_release_expiry(monkeypatch):
    app, sdk, manager, engine, scope, history = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        # Same aggregate count, different trades after an intervening winner.
        history.items = [History.loss(index) for index in (7, 6, 5)] + [
            {**History.loss(4), 'realized_pnl': 10}] + history.items
        await engine._evaluate_loss_streak_trades()
        assert await engine._cache.get_loss_streak_trades() == 3
        assert not await engine._cache.is_daily_halt()
        await expire_release(engine)
        assert await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 2
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['unfilled_order', 'partial_fill'])
async def test_trade_sequence_tracks_financial_fills_instead_of_unfilled_orders(monkeypatch, change):
    app, sdk, manager, engine, scope, history = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        if change == 'unfilled_order':
            history.items.insert(0, {**History.loss(4), 'status': 'Submitted', 'filled_quantity': 0})
        else:
            history.items[0]['filled_quantity'] = 2
        await engine._evaluate_loss_streak_trades()
        assert await engine._cache.get_loss_streak_trades() == 3
        assert not await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 1
        await expire_release(engine)
        assert await engine._cache.is_daily_halt()
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('risk_kind', ['drawdown', 'daily_loss'])
async def test_worsened_financial_breach_waits_for_release_expiry(monkeypatch, risk_kind):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    engine._orders_client = History()
    engine._orders_client.items = []
    await engine._evaluate_loss_streak_trades()
    if risk_kind == 'daily_loss':
        settings = json.loads(await manager.client.get('risk:broker_account:settings:logical'))
        settings.update(max_drawdown_ratio=1, daily_max_loss=5)
        await manager.client.set('risk:broker_account:settings:logical', json.dumps(settings))

    async def update_risk(equity, daily_pnl):
        observation = snapshot('synthetic-live', equity)
        if risk_kind == 'daily_loss':
            observation['metrics']['RealizedPnLToday'] = daily_pnl
        await engine._update_drawdown_from_account_snapshot(observation)

    await update_risk(90, -6)
    assert await engine._cache.is_daily_halt()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        before = len(notifications(engine))
        for equity, daily_pnl in ((90, -6), (91, -5.5), (90, -6)):
            await update_risk(equity, daily_pnl)
            assert not await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == before
        assert await engine._cache.get_day_peak_equity() == 100
        await update_risk(89, -7)
        assert not await engine._cache.is_daily_halt()
        await expire_release(engine)
        assert await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == before + 1
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_policy_is_recorded_but_global_halt_waits_for_release_expiry(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        settings = json.loads(await manager.client.get('risk:broker_account:settings:logical'))
        settings['max_loss_streak_trades'] = 2
        await manager.client.set('risk:broker_account:settings:logical', json.dumps(settings))
        await engine._evaluate_loss_streak_trades()
        assert not await engine._cache.is_daily_halt()
        await expire_release(engine)
        assert await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 2
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_old_losses_stay_acknowledged_across_day_boundary(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        value = snapshot('synthetic-live', 100)
        value['updated_at'] = (datetime.fromisoformat(value['updated_at']) + timedelta(days=1)).isoformat()
        await engine._update_drawdown_from_account_snapshot(value)
        await engine._evaluate_loss_streak_trades()
        assert not await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 1
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_release_overlapping_an_old_evaluation_does_not_restore_halt(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    await engine._cache.set_daily_halt(False)
    entered, resume = asyncio.Event(), asyncio.Event()
    write = engine._cache.set_daily_halt_with_ttl
    paused = False

    async def delayed_write(active, *, until):
        nonlocal paused
        if not paused:
            paused = True
            entered.set()
            await resume.wait()
        await write(active, until=until)

    monkeypatch.setattr(engine._cache, 'set_daily_halt_with_ttl', delayed_write)
    evaluation = asyncio.create_task(engine._evaluate_daily_halt())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        resume.set()
        await asyncio.wait_for(evaluation, 2)
        assert not await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 1
    finally:
        evaluation.cancel()
        await asyncio.gather(evaluation, return_exceptions=True)
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_repaired_settings_are_rechecked_at_release_expiry(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    policy = await manager.client.get('risk:broker_account:settings:logical')
    try:
        await manager.client.set('risk:broker_account:settings:logical', 'invalid-json')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client, with_id=False)
        await manager.client.set('risk:broker_account:settings:logical', policy)
        await engine._evaluate_loss_streak_trades()
        assert not await engine._cache.is_daily_halt()
        await expire_release(engine)
        assert await engine._cache.is_daily_halt()
        assert len(notifications(engine)) == 2
    finally:
        await sdk.aclose()
        await manager.client.aclose()
