import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.exchange import ExchangeAudience
from ati_shared_sdk.common.options.exchange_client import ExchangeBundlePage
from src.options_service.exchange_pull import LocalInboxPuller
from src.options_service.repository import LocalOptionsRepository
from tests.risk_service.test_exposure_repository_mariadb import database

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def test_push_replay_drains_catalog_and_saved_pages_once_without_failed_item_starvation():
    async def scenario():
        async with database() as (_, scope, _, sessions):
            sql = (ROOT/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                for suffix in ('LOCAL_ORCHESTRATION', 'LOCAL_IMPORTS'):
                    block = sql.split(f'-- ATI_OPTIONS_V9_{suffix}_BEGIN')[1].split(f'-- ATI_OPTIONS_V9_{suffix}_END')[0]
                    for statement in block.split(';'):
                        if statement.strip():
                            await session.execute(statement)
            audience = ExchangeAudience('tenant', scope.account_id, 'LIVE', 'audience')
            items = [dict(bundle_id=f'bundle-{i:03}', instance_id=audience.instance_id, environment=audience.environment,
                state='AVAILABLE', resource_version=1, payload_hash=digest(i), expires_at=utc_string(datetime.now(timezone.utc)+timedelta(hours=1)), error_code=None)
                for i in range(102)]
            async def listing(*, cursor, limit):
                start = int(cursor or '0')
                return ExchangeBundlePage(items=items[start:start+limit], next_cursor=str(start+limit) if start+limit<len(items) else None,
                    as_of=utc_string(datetime.now(timezone.utc)), projection_revision=1)
            transport = N(base_url='http://synthetic-exchange', list_bundles=AsyncMock(side_effect=listing))
            imports = N(verifier=N(audience=audience))
            puller = LocalInboxPuller(LocalOptionsRepository(sessions), imports, transport, scope.account_id)
            visited = []
            async def receive(item):
                visited.append(item['bundle_id'])
                async with sessions() as session:
                    if item['bundle_id'] != 'bundle-000':
                        await session.execute("UPDATE option_local_exchange_pull_item SET state='RECEIVED' WHERE scope_hash=:scope AND bundle_id=:id",
                            dict(scope=puller.scope, id=item['bundle_id']))
                    else:
                        await session.execute("UPDATE option_local_exchange_pull_item SET next_attempt_at=UTC_TIMESTAMP(6)+INTERVAL 1 DAY WHERE scope_hash=:scope AND bundle_id=:id",
                            dict(scope=puller.scope, id=item['bundle_id']))
            puller.receive = AsyncMock(side_effect=receive)
            try:
                await puller.replay()
                assert visited == [item['bundle_id'] for item in items]
                assert transport.list_bundles.await_count == 3
                visited.clear()
                restarted = LocalInboxPuller(LocalOptionsRepository(sessions), imports, transport, scope.account_id)
                restarted.receive = puller.receive
                await restarted.replay()
                assert visited == ['bundle-000'], 'New pushed evidence bypasses old backoff without redownloading received identities'
                assert transport.list_bundles.await_count == 6
                async with sessions() as session:
                    state = (await session.execute('SELECT lease_token,lease_until FROM option_local_exchange_pull WHERE scope_hash=:scope', dict(scope=puller.scope))).mappings().one()
                    assert state['lease_token'] is None and state['lease_until'] is None
            finally:
                async with sessions() as session:
                    await session.execute('DELETE FROM option_local_exchange_pull_item WHERE scope_hash=:scope', dict(scope=puller.scope))
                    await session.execute('DELETE FROM option_local_exchange_pull WHERE scope_hash=:scope', dict(scope=puller.scope))
    asyncio.run(scenario())
