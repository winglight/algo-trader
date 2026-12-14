import asyncio
from datetime import datetime,timedelta,timezone
from pathlib import Path
import re
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_normalization import RunnerOptionNormalizer
from src.broker_runner.options_lifecycle import OptionLifecycleArchive
from algo_trader_broker_sdk.options_events import OptionRawEvent
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendar,OptionCalendarSource,OptionTradingSession
from ati_shared_sdk.common.options.canonical import canonical_bytes,utc_string
from src.broker_runner.options_calendar_rules import local_time
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame
from tests.broker_runner.test_options_native_events_mariadb import RAW, native_adapter
from tests.options_change_fixture import MemoryChangeSignals
from tests.broker_runner.test_options_journal_mariadb import database

pytestmark=pytest.mark.integration


def test_background_worker_replays_callbacks_and_restores_calendar_without_downloading():
    async def scenario():
        async with database() as (journal,target,sessions,context,selection):
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                await session.execute(re.search(r'CREATE TABLE IF NOT EXISTS broker_option_lifecycle_evidence \([\s\S]*?;',source).group())
            adapter, backend = await native_adapter(context, journal)
            active = context.active_adapter()
            active.decode_option_event = adapter.decode_option_event
            activity_download = AsyncMock(side_effect=AssertionError('Cannot download broker activity'))
            order_download = AsyncMock(side_effect=AssertionError('Cannot download broker orders'))
            active.read_option_activity_page = activity_download
            active.read_option_order_evidence = order_download
            await context.establish(selection)
            context.normalizer=RunnerOptionNormalizer(journal)
            context.journal=journal
            journal.signals=MemoryChangeSignals()
            now=datetime.now(timezone.utc)
            day=(now.astimezone(ZoneInfo('America/New_York'))+timedelta(days=1)).date().isoformat()
            native_scope=context.scope(target)
            calendar=OptionCalendar(native_scope,day,'America/New_York',utc_string(now),utc_string(now+timedelta(minutes=5)),
                'synthetic-calendar',(OptionCalendarSource('https://calendar.example.test',utc_string(now),
                    utc_string(now-timedelta(days=1)),utc_string(now+timedelta(days=2)),'fixture'),),
                (OptionTradingSession('opt_'+'b'*64,day,True,local_time(day,'09:30'),local_time(day,'16:00'),
                    local_time(day,'15:30'),local_time(day,'15:45'),local_time(day,'17:00'),()),))
            archive=OptionLifecycleArchive(sessions)
            await archive.retain(native_scope,b'<original-non-calendar-evidence/>')
            await archive.retain(native_scope,canonical_bytes(dict(source='REVIEWED_OPTION_CALENDAR',result=dataclass_to_payload(calendar))))
            actor=RunnerOptionActivityWorker(context,journal)
            completed=asyncio.Queue()
            original=actor.run_once
            async def tracked(**kwargs):
                result=await original(**kwargs)
                completed.put_nowait(result)
                return result
            actor.run_once=tracked
            task=asyncio.create_task(actor.run())
            try:
                first=await asyncio.wait_for(completed.get(),5)
                assert 'backfill' not in first
                assert len(actor.timers)==3, 'Restart must restore actual saved calendar boundaries without periodic calendar queries'
                await backend.receive_trade(CapturedTradeFrame(RAW,backend.raw_handler))
                next_result=await asyncio.wait_for(completed.get(),5)
                assert 'backfill' not in next_result
                # This uses the same trusted sink as native order/account
                # reads, whose READ provenance must never become another PUSH.
                await adapter._option_evidence_handler(OptionRawEvent(context.scope(target),'opaque-read',b'{}'))
                await asyncio.sleep(.05)
                assert completed.empty()
                activity_download.assert_not_awaited()
                order_download.assert_not_awaited()
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                async with sessions() as session:
                    await session.execute('DELETE FROM broker_option_lifecycle_evidence WHERE account_key=:key',dict(key=native_scope.execution_target))
    asyncio.run(scenario())
