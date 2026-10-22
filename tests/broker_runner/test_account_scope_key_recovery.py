"""Connected account discovery recovers legacy storage without encryption or keys."""

from dataclasses import replace
from datetime import datetime, timezone
from types import MethodType
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.broker.dto import AccountSummaryItem
from src.broker_runner.account_service import BrokerAccountProfileService
from src.broker_runner.account_binding_recovery import recover_account_binding
from src.broker_runner.account_models import ManagementMode
from src.broker_runner.performance_scope import (
    PerformanceAccountScopeError, persisted_performance_scope,
)
from src.orders.daily_metrics_cache import BindingVersion, DailyMetricsCache
from src.orders.performance_service import (
    CurrentPerformanceAccountScope, PerformanceScopeError,
)
from src.orders.repository import OrderRepository
from src.orders.routes.orders import router
from tests.broker_runner.test_database_account_profiles import _Repository, _catalog
from tests.orders.performance_fixtures import FactsRepository, shared_close


@pytest.mark.asyncio
async def test_keyless_discovery_recovers_503_without_reusing_legacy_account_history():
    class Repository(_Repository):
        def __init__(self):
            super().__init__(_catalog())
            self.accounts = {}

        async def account_view(self, account_id):
            return self.accounts.get(account_id)

        async def bind_broker_account(self, **values):
            profile = self.profiles[values['profile'].profile_id]
            account_id = values['account_id']
            self.accounts[account_id] = {
                'id': account_id, 'profile_id': profile.id, 'status': 'active',
                'broker_account_ref': values['account_ref'],
                'broker_account_ref_hash': values['account_hash'],
            }
            self.profiles[profile.profile_id] = replace(
                profile, current_broker_account_id=account_id, revision=profile.revision + 1,
            )
            return True

        async def record_fund_snapshot(self, account_id, snapshot):
            assert snapshot.broker_account_ref == 'CURRENT_TEST_ACCOUNT'
            assert account_id != old_id
            return True

        async def fund_state(self, account_id):
            return None

    repository = Repository()
    service = BrokerAccountProfileService(repository)
    await service.create_profile({
        'profile_id': 'paper', 'adapter_type': 'alpaca_paper',
        'config': {'data_feed': 'iex'}, 'secrets': {'api_key': 'a', 'secret': 'b'},
    }, actor='test')
    old_id = str(uuid4())
    profile = replace(repository.profiles['paper'],
                      management_mode=ManagementMode.DEPLOYMENT_SINGLETON,
                      current_broker_account_id=old_id, revision=2)
    repository.profiles['paper'] = profile
    old_encrypted_ref = b'legacy-unreadable-ciphertext'
    repository.accounts[old_id] = {
        'id': old_id, 'profile_id': profile.id, 'status': 'verified',
        'broker_account_ref_enc': old_encrypted_ref,
        'broker_account_ref_hash': 'f' * 64,
    }

    async def scope():
        try:
            value = await persisted_performance_scope(service, 'paper', 'alpaca_paper')
        except PerformanceAccountScopeError as exc:
            raise PerformanceScopeError(exc.code, exc.detail.get('reason')) from None
        return CurrentPerformanceAccountScope(
            value['adapterId'], value['profileId'], value['brokerAccountId'], value['account'],
            value['profileRevision'],
        )

    async def binding():
        current = repository.profiles['paper']
        return BindingVersion('paper', current.adapter_type, current.current_broker_account_id, current.revision)

    rows = shared_close()
    for row in rows:
        row.update(account='CURRENT_TEST_ACCOUNT', adapter_id='alpaca_paper',
                   fill_adapter_id='alpaca_paper', fill_time=datetime.now(timezone.utc))
    facts = FactsRepository(rows + [dict(row, account='HISTORICAL_TEST_ACCOUNT') for row in rows])
    facts.performance_account_scope_provider = scope
    facts.list_spec_deployment_daily_metrics = MethodType(OrderRepository.list_spec_deployment_daily_metrics, facts)
    facts.daily_metrics_cache = DailyMetricsCache(facts, binding)
    app = FastAPI()
    app.state.order_repository = facts
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://orders') as client:
        with pytest.raises(PerformanceScopeError, match='ACCOUNT_SCOPE_UNAVAILABLE'):
            await facts.daily_metrics_cache.refresh()
        response = await client.get('/orders/spec-daily-metrics', params={'deployment_ids': 1})
        assert response.status_code == 503
        assert response.json()['detail']['reason'] == 'ACCOUNT_VALUE_INVALID'

        # A normal connected-account callback registers readable identity automatically.
        ready = False
        async def recovered(rows):
            nonlocal ready
            ready = True
            await facts.daily_metrics_cache.refresh()
        startup = asyncio.create_task(asyncio.sleep(0))
        adapter = SimpleNamespace(adapter_id="alpaca_paper", get_account_summary=AsyncMock(return_value=[AccountSummaryItem(
            account='CURRENT_TEST_ACCOUNT', tag='NetLiquidation', value='1000', currency='USD',
        )]))
        await recover_account_binding(service, startup=startup, active_adapter=lambda: adapter,
            active_profile=lambda: "paper", binding_available=lambda: ready, recovered=recovered)
        response = await client.get('/orders/spec-daily-metrics', params={'deployment_ids': 1})
        assert response.status_code == 200, response.text
        assert response.json()['items'][0]['dailyPnl'] == 197.5
        assert repository.accounts[old_id]['broker_account_ref_enc'] == old_encrypted_ref
        assert repository.profiles['paper'].current_broker_account_id != old_id
        assert repository.profiles['paper'].revision == 3
        assert 'TEST_ACCOUNT' not in response.text
