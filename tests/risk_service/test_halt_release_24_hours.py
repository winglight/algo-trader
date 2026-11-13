"""A release is account-scoped, durable and expires after exactly 24 hours."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from test_halt_release_reassessment import setup_halt, release, expire_release


@pytest.mark.asyncio
async def test_gateway_returns_fixed_expiry_and_duplicate_does_not_extend_it(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            params = {'broker_account_id': 'logical', 'reset_request_id': str(uuid4())}
            response = (await client.post('/risk/global-halt/clear', params=params)).json()
            assert response['haltRelease']['active']
            original = await engine._cache.load_halt_release()
            assert datetime.fromisoformat(original['releaseUntil']) - datetime.fromisoformat(original['resetAt']) == timedelta(hours=24)
            assert (await client.get('/risk/global-status', params={'broker_account_id': 'logical'})).json()['haltRelease'] == response['haltRelease']
            assert (await client.get('/risk/global-halt/diagnostics', params={'broker_account_id': 'logical'})).json()['haltRelease'] == response['haltRelease']
            replay = (await client.post('/risk/global-halt/clear', params=params)).json()
            assert replay['replayed'] and replay['haltRelease'] == response['haltRelease']
            assert await engine._cache.load_halt_release() == original
    finally:
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_losing_day_boundary_records_history_but_cannot_rehalt_until_expiry(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    try:
        settings_before = await manager.client.get('risk:broker_account:settings:logical')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        await engine._cache.set_loss_streak_days(2)
        monkeypatch.setattr(engine, '_calculate_daily_pnl', lambda: async_value(-100))
        await engine._evaluate_loss_streak_days('2026-11-12')
        assert await engine._cache.get_loss_streak_days() == 3
        assert await engine._cache.get_halt_until() is None
        assert not await engine._cache.is_daily_halt()
        await expire_release(engine)
        assert await engine._cache.get_halt_until() is not None
        assert await engine._cache.get_loss_streak_days() == 3
        assert await manager.client.get('risk:broker_account:settings:logical') == settings_before
        expired = await engine._cache.load_halt_release()
        assert expired['expiryEvaluatedAt']
    finally:
        await sdk.aclose()
        await manager.client.aclose()


async def async_value(value):
    return value


@pytest.mark.asyncio
async def test_restart_rearms_one_deadline_and_stale_expiry_cannot_end_new_release(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    restarted = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
            old_release = await engine._cache.load_halt_release()
            restarted = type(engine)(engine._settings, manager, engine._pubsub, engine._orders_client)
            await restarted._arm_halt_release_expiry(scope)
            first = restarted._release_timers[scope]
            await restarted._arm_halt_release_expiry(scope)
            assert restarted._release_timers[scope] == first
            assert first[1].when() - asyncio.get_running_loop().time() > 23.99 * 3600
            await release(client)
            newest = await engine._cache.load_halt_release()
            assert newest != old_release
            await restarted._expire_halt_release(scope, old_release)
            assert await engine._cache.load_halt_release() == newest
            assert not await engine._cache.is_daily_halt()
        # The pending reset belongs to one actual account only.
        await restarted._cache.bind_scope(adapter_id='ibkr_paper', account='other-account', broker_account_id='other')
        assert not (await restarted._cache.halt_release_status())['active']
    finally:
        if restarted:
            await restarted.stop()
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_old_loss_day_evaluation_cannot_overwrite_a_concurrent_reset(monkeypatch):
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    entered, resume = asyncio.Event(), asyncio.Event()
    write = engine._cache.set_halt_until
    async def delayed_write(until):
        if until:
            entered.set()
            await resume.wait()
        await write(until)
    monkeypatch.setattr(engine._cache, 'set_halt_until', delayed_write)
    monkeypatch.setattr(engine, '_calculate_daily_pnl', lambda: async_value(-100))
    await engine._cache.set_loss_streak_days(2)
    evaluation = asyncio.create_task(engine._evaluate_loss_streak_days('2026-11-12'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        resume.set()
        await asyncio.wait_for(evaluation, 2)
        assert (await engine._cache.halt_release_status())['active']
        assert await engine._cache.get_halt_until() is None
        assert not await engine._cache.is_daily_halt()
    finally:
        evaluation.cancel()
        await asyncio.gather(evaluation, return_exceptions=True)
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_expiry_fires_once_without_market_or_order_events(monkeypatch):
    import json
    from types import SimpleNamespace
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    reached = asyncio.Event()
    original_signals = engine.signals
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://gateway') as client:
            await release(client)
        receipt = await engine._cache.load_halt_release()
        until = datetime.now(timezone.utc) + timedelta(milliseconds=40)
        receipt.update(resetAt=(until - timedelta(hours=24)).isoformat(), releaseUntil=until.isoformat())
        await manager.client.set(await engine._cache._key('risk:global:halt:release_baseline'), json.dumps(receipt))
        original_signals = engine.signals
        def notified(topic, subject='*'):
            if topic == 'risk.global.scope':
                reached.set()
        engine.signals = SimpleNamespace(notify=notified)
        await engine._arm_halt_release_expiry(scope)
        await asyncio.wait_for(reached.wait(), 2)
        assert await engine._cache.is_daily_halt()
        assert scope not in engine._release_timers
        assert (await engine._cache.load_halt_release())['expiryEvaluatedAt']
        engine.signals = original_signals
    finally:
        engine.signals = original_signals
        await engine.stop()
        await sdk.aclose()
        await manager.client.aclose()


@pytest.mark.asyncio
async def test_upgrade_does_not_convert_a_legacy_reset_or_clear_its_halt(monkeypatch):
    import json
    app, sdk, manager, engine, scope, _ = await setup_halt(monkeypatch)
    try:
        original = datetime.now(timezone.utc) - timedelta(hours=6)
        legacy = {'resetAt': original.isoformat(), 'day': '2026-11-12'}
        key = await engine._cache._key('risk:global:halt:release_baseline')
        await manager.client.set(key, json.dumps(legacy))
        await engine._cache.set_halt_until((datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        before_until = await engine._cache.get_halt_until()
        await engine._evaluate_daily_halt()
        state = await engine._cache.halt_release_status()
        assert state == {"active": False, "until": None}
        assert await engine._cache.is_daily_halt()
        assert await engine._cache.get_halt_until() == before_until
        assert await engine._cache.load_halt_release() == legacy
        assert not engine._cache.halt_release_window({'schemaVersion': 'account-halt-release.v2', 'resetAt': original.isoformat()})['active']
    finally:
        await sdk.aclose()
        await manager.client.aclose()
