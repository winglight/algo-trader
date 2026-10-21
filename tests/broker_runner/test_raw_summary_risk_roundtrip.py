"""Real Broker HTTP -> Account conversion/publication -> Risk, entirely synthetic."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from ati_shared_sdk.common.broker.dto import AccountSummaryItem
from src.account.service import AccountDataService
from test_runtime_account_identity import runtime as runtime, _rows
from test_account_identity_scope import runtime as make_risk


@pytest.mark.asyncio
async def test_raw_account_data_survives_unverified_mapping_and_preserves_actual_baseline(request):
    producer = request.getfixturevalue("runtime")
    risk = make_risk()
    forwarded = []
    async def cached(): return None, ()
    async def update(account, positions): pass
    async def prices(*args, **kwargs): pass
    async def publish(channel, payload, signature, **kwargs):
        if channel == 'account.snapshots':
            forwarded.append(payload)
            await risk._update_drawdown_from_account_snapshot(payload)
    service = SimpleNamespace(
        _cache=SimpleNamespace(get=cached, update=update), _account_snapshots_by_id={},
        _account_update_pending_accounts=set(), _primary_account_id=None,
        _positions_by_account={}, _schedule_account_update_publish=lambda: None,
        _pubsub=object(), _account_update_publish_pending=False,
        _account_channel='account.snapshots', _positions_channel='account.positions',
        _publish_if_changed=publish, _publish_position_prices=prices,
        _strip_position_update_volatility=lambda value: value,
    )
    async def consume(response):
        assert response.status_code == 200, response.text
        rows = [AccountSummaryItem(**item) for item in response.json()]
        await AccountDataService._handle_ib_account_update(service, rows)
        actual = rows[0].account
        account = service._account_snapshots_by_id[actual]
        await AccountDataService._publish(service, account, [])
        return await risk._cache.active_scope()

    with TestClient(producer.app) as client:
        producer.rows = _rows('PAPER-TEST', value='100000')
        paper_scope = await consume(client.get('/broker/account/summary'))
        assert forwarded[-1]['broker_account_id']
        assert 'broker_account_identity_verified' not in forwarded[-1]
        producer.rows = _rows('LIVE-TEST', value='11040')
        live_scope = await consume(client.get('/broker/account/summary'))
        assert live_scope != paper_scope
        assert 'broker_account_identity_verified' not in forwarded[-1]
        assert not forwarded[-1].get('broker_account_id')
        assert forwarded[-1]['metrics']['NetLiquidation'] == 11040
        assert await risk._cache.get_day_peak_equity() == 11040
        assert await risk._cache.get_drawdown_ratio() == 0
        assert not await risk._cache.is_daily_halt()
        producer.bind('logical-live', 'LIVE-TEST')
        producer.app.state.active_account_binding = None
        producer.rows = _rows('LIVE-TEST', value='10929.6')
        assert await consume(client.get('/broker/account/summary')) == live_scope
        assert forwarded[-1]['broker_account_id']
        assert 'broker_account_identity_verified' not in forwarded[-1]
        assert await risk._cache.get_day_peak_equity() == 11040
        assert await risk._cache.get_drawdown_ratio() == pytest.approx(.01)
        producer.rows = _rows('PAPER-TEST', value='99000')
        assert await consume(client.get('/broker/account/summary')) == paper_scope
        assert 'broker_account_identity_verified' not in forwarded[-1]
        assert await risk._cache.get_day_peak_equity() == 100000
        assert await risk._cache.get_drawdown_ratio() == .01
        assert not await risk._cache.is_daily_halt()
