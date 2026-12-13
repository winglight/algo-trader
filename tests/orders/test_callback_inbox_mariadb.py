import os
from urllib.parse import urlparse

import pytest

from ati_shared_sdk.common.broker.trade_callbacks import TradeCallbackPage
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.broker_runner.trade_update_journal import TradeUpdateJournal
from src.orders.callback_inbox import CallbackInbox


@pytest.mark.integration
@pytest.mark.asyncio
async def test_durable_handoff_replays_after_restart_without_resubmitting_broker_requests():
    url = os.getenv('ATI_OPTIONS_TEST_DB_URL')
    if not url:
        pytest.skip('ATI_OPTIONS_TEST_DB_URL required')
    assert urlparse(url).path.lstrip('/').startswith('ati_options_test')
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    journal = TradeUpdateJournal(sessions)
    try:
        await journal.ensure_schema()
        reads, applied = [], []
        ready = {'first': False, 'second': True}

        class Runner:
            async def retained_trade_callbacks(self, after, limit):
                reads.append(after)
                return TradeCallbackPage(after=after, items=await journal.page(after, limit))

        async def apply(payload):
            reference = payload['client_order_id']
            if ready.get(reference):
                applied.append(reference)
            return ready.get(reference, True)

        inbox = CallbackInbox(sessions, Runner(), apply, None)
        await inbox.ensure_schema()
        await journal.append(dict(adapter_id='ibkr_paper', client_order_id='first'))
        await journal.append(dict(adapter_id='ibkr_paper', client_order_id='second'))
        await inbox.collect()
        await inbox.replay()
        assert applied == ['second']

        ready['first'] = True
        restarted = CallbackInbox(sessions, Runner(), apply, None)
        await restarted.collect()
        await restarted.replay()
        await restarted.replay()
        assert reads[1] == reads[0] + 2
        assert applied == ['second', 'first']
    finally:
        await engine.dispose()
