"""Explicit isolated MariaDB: retained sources survive fresh engine/store state."""
import os
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery
from src.broker_runner.underlying_reference_store import UnderlyingReferenceStore, scope_key
from tests.broker_runner.test_underlying_reference_store import quote

pytestmark=pytest.mark.integration


@pytest.mark.asyncio
async def test_retained_original_source_survives_engine_disposal_and_recreated_store_without_broker():
    url=os.getenv('ATI_OPTIONS_TEST_DB_URL')
    if not url:pytest.skip('Explicit isolated MariaDB test URL required; no service DB fallback')
    assert urlparse(url).path.lstrip('/').startswith('ati_options_test')
    old=quote();old=quote(context=old.context.model_copy(update={'account_id':'test-'+str(uuid4())}))
    query=UnderlyingResearchQuery(context=old.context.model_copy(update={'expected_generation':2}),underlying='QQQ')
    engine=create_async_engine(DatabaseSettings(url))
    try:
        store=UnderlyingReferenceStore(engine.session_factory())
        await store.initialize()
        await store.retain(old)
        await store.retain(quote(context=old.context,as_of='2026-11-13T21:00:00Z',observed_at='2026-11-13T22:00:00Z'))
        await store.retain(quote(context=old.context,bid=None,ask=None))
        await engine.dispose()
        engine=create_async_engine(DatabaseSettings(url))
        restarted=UnderlyingReferenceStore(engine.session_factory())
        result=await restarted.latest(query)
        assert result.observation==old and result.query.context.expected_generation==2
        assert result.observation.context.expected_generation==1 and result.observation_hash
        async with engine.session_factory()() as session:
            count=(await session.execute('SELECT COUNT(*) AS n FROM broker_underlying_reference WHERE scope_key=:key',
                dict(key=scope_key(old.context)))).mappings().first()['n']
            assert count==2
    finally:
        async with engine.session_factory()() as session:
            await session.execute('DELETE FROM broker_underlying_reference WHERE scope_key=:key',dict(key=scope_key(old.context)))
        await engine.dispose()
