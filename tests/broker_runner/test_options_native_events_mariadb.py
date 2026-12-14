"""Actual Alpaca callback → Runner transaction → Orders durable raw inbox.

Frames and verified native accounts are synthetic. No broker is contacted.
The fixture supplies other extension methods; the production Alpaca adapter
continues to advertise no options/1.0 capability until those are implemented.
"""

import asyncio
from base64 import b64decode
from dataclasses import replace
from pathlib import Path
import sys

import pytest

from algo_trader_broker_sdk.options_events import OptionRawEvent
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_lease_service import RunnerOptionContextGuard
from src.orders.options_store import row
from tests.options_change_fixture import MemoryChangeSignals
from tests.broker_runner.test_options_journal_mariadb import database, query, runner_http, target_of
from tests.orders.test_options_groups_mariadb import database as orders_database

# Load the existing independent adapter source for this integration fixture;
# production services import its installed public package only.
ADAPTER = Path(__file__).resolve().parents[2] / "adapters/packages/alpaca-paper/src"
sys.path.insert(0, str(ADAPTER))
from algo_trader_broker_adapter_alpaca_paper import AlpacaPaperAdapter
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame, create_trading_stream

pytestmark = pytest.mark.integration
RAW = b'{"stream":"trade_updates","data":{"event":"partial_fill","execution_id":"activity::full-native-id","qty":"1","price":1.123456789012,"order":{"asset_class":"us_option","id":"synthetic-native-order"}}}'


async def native_adapter(context, journal):
    extension = context.active_adapter()
    class Backend:
        raw_handler = None
        def set_raw_trade_handler(self, handler): self.raw_handler = handler

        async def start_trade_updates(self, handler, on_failure):
            self.receive_trade = handler
    backend = Backend()
    adapter = AlpacaPaperAdapter({"alpaca_api_key_id": "fixture", "alpaca_secret_key": "fixture"}, backend=backend)
    adapter._account_id, adapter._connected = extension.native, True
    # Keep the real verified profile/connection fixture. Only its native sink
    # is replaced with the actual adapter implementation under test.
    extension.set_option_event_handler = adapter.set_option_event_handler
    context.journal = journal
    await adapter._start_trade_updates()
    return adapter, backend


def test_native_sdk_loop_and_callback_persist_exact_raw_before_orders_consumes_after_restart():
    pytest.importorskip("alpaca")
    async def scenario():
        async with database() as (journal, target, _, context, request), orders_database(target) as (_, _, sessions, _):
            journal.signals = MemoryChangeSignals()
            adapter, backend = await native_adapter(context, journal)
            await context.establish(request)
            stream = create_trading_stream(adapter._settings, lambda: backend.raw_handler)
            class Socket:
                async def recv(self):
                    stream._should_run = False
                    return RAW
            stream._ws = Socket()
            stream.subscribe_trade_updates(backend.receive_trade)
            await stream._consume()
            original = await journal.page(query(target))
            assert original.head_sequence == 1 and original.events[0].kind == "RAW"
            receipt = original.events[0].raw
            assert receipt.native_event_id == "activity::full-native-id"
            assert b64decode(receipt.raw_payload_base64) == RAW
            assert sum(topic == 'runner.options.native' for topic, _ in journal.signals.events) == 1
            async with runner_http(journal, context) as (client, _, _):
                collector = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                first = await collector.collect(target, limit=10)
                assert first["consumed_sequence"] == 1 and first["unresolved_receipts"] == 1
                restarted = OptionJournalCollector(sessions, client, RunnerOptionContextGuard(client))
                second = await restarted.collect(target, limit=10)
                assert second["consumed_sequence"] == 1 and second["unresolved_receipts"] == 1
                assert "complete" not in second
            async with sessions() as session:
                record = await row(session, "SELECT r.raw_payload FROM option_broker_feed_event e JOIN option_order_raw_inbox r ON r.receipt_id=e.local_receipt_id WHERE e.runner_receipt_id=:id", {"id": receipt.receipt_id})
                assert record["raw_payload"] == RAW
    asyncio.run(scenario())


def test_queued_native_frame_retains_historical_scope_after_connection_generation_changes():
    async def scenario():
        async with database() as (journal, old, _, context, request):
            adapter, backend = await native_adapter(context, journal)
            await context.establish(request)
            captured = CapturedTradeFrame(RAW, backend.raw_handler)
            context.connection_changed()
            assert backend.raw_handler is None
            current = target_of(await context.establish(request))
            assert current.expected_generation == old.expected_generation + 1
            await backend.receive_trade(captured)
            await backend.receive_trade(CapturedTradeFrame(RAW, backend.raw_handler))
            page = await journal.page(query(current))
            assert [item.raw.observed_target for item in page.events] == [old, current]
            assert page.events[0].raw.raw_hash == page.events[1].raw.raw_hash
            assert page.events[0].raw.receipt_id != page.events[1].raw.receipt_id
            await context.close()
            assert backend.raw_handler is None
    asyncio.run(scenario())


def test_scoped_sink_rejects_forged_event_scope_and_propagates_database_failure_without_receipt(monkeypatch):
    async def scenario():
        async with database() as (journal, target, _, context, request):
            extension, handlers = context.active_adapter(), []
            extension.set_option_event_handler = lambda verified, handler: handlers.append((verified, handler))
            context.journal = journal
            await context.establish(request)
            verified, handler = handlers[-1]
            with pytest.raises(OptionDomainError, match="BROKER_EVIDENCE_SCOPE_MISMATCH"):
                await handler(OptionRawEvent(replace(verified.scope, expected_generation=9), "fixture", RAW))
            async def fail(*args): raise RuntimeError("fixture storage unavailable")
            monkeypatch.setattr(journal, "_append", fail)
            with pytest.raises(RuntimeError, match="storage unavailable"):
                await handler(OptionRawEvent(verified.scope, "fixture", RAW))
            assert (await journal.page(query(target))).head_sequence == 0
    asyncio.run(scenario())
