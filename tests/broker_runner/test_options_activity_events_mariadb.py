import asyncio
from datetime import datetime,timedelta,timezone
from pathlib import Path
import re
import json
from zoneinfo import ZoneInfo

import pytest

from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_activity_interpretation import RunnerOptionActivityInterpreter
from src.broker_runner.options_backfill import RunnerOptionActivityBackfill
from src.broker_runner.options_normalization import RunnerOptionNormalizer
from src.broker_runner.options_lifecycle import OptionLifecycleArchive
from algo_trader_broker_sdk.options_events import OptionRawEvent
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendar,OptionCalendarSource,OptionTradingSession
from ati_shared_sdk.common.options.canonical import canonical_bytes,utc_string
from src.broker_runner.options_calendar_rules import local_time
from algo_trader_broker_adapter_alpaca_paper.raw_stream import CapturedTradeFrame
from tests.broker_runner.test_options_native_events_mariadb import RAW
from tests.options_change_fixture import MemoryChangeSignals
from tests.broker_runner.test_options_backfill_mariadb import connect,page,records,request
from tests.broker_runner.test_options_journal_mariadb import database

pytestmark=pytest.mark.integration


def test_one_source_drains_all_activity_pages_and_attempts_over_two_hundred_unresolved_records_once():
    async def scenario():
        async with database() as (journal,target,sessions,context,selection):
            identifiers=[f'native-{i:03}' for i in range(201)]
            pages={None:page(*identifiers[:100]),identifiers[99]:page(*identifiers[100:200]),
                identifiers[199]:page(identifiers[200]),identifiers[200]:b'[]'}
            adapter,_,calls=await connect(context,journal,selection,pages)
            context.active_adapter().decode_option_event=adapter.decode_option_event
            context.active_adapter().read_option_order_evidence=adapter.read_option_order_evidence
            context.normalizer=RunnerOptionNormalizer(journal)
            actor=RunnerOptionActivityWorker(context,RunnerOptionActivityBackfill(journal),RunnerOptionActivityInterpreter(journal),None)
            result=await actor.run_once(drain=True)
            assert result['backfill'].pagination_exhausted and result['backfill'].pages_indexed==4
            assert len(calls)==4
            work=await records(sessions,target,'broker_option_activity_work')
            assert len(work)==201 and all(item['processing_state']=='PENDING' for item in work)
            assert result['interpretation'].published==0 and result['interpretation'].pending==201
            # A qualification/archive source replays evidence without another
            # native activity download. Failed records remain explicit.
            await actor.run_once(drain=True,acquire=False)
            assert len(calls)==4
            assert not await records(sessions,target,'broker_option_raw_event')
    asyncio.run(scenario())


def test_new_or_revised_declared_financial_activity_notifies_account_once_while_exact_overlap_does_not():
    async def scenario():
        async with database() as (journal,target,_,context,selection):
            raw=lambda amount:json.dumps([dict(id='fee-1',activity_type='FEE',net_amount=amount)]).encode()
            pages={None:raw('-0.65'),'fee-1':b'[]'}
            await connect(context,journal,selection,pages)
            journal.signals=MemoryChangeSignals()
            collector=RunnerOptionActivityBackfill(journal)
            await collector.collect(request(target,scan='fee-first',budget=2),context)
            financial=lambda:[hint for hint in journal.signals.events if hint[0]=='runner.options.financial']
            assert len(financial())==1
            await collector.collect(request(target,scan='fee-overlap',budget=2),context)
            assert len(financial())==1
            pages[None]=raw('-0.6')
            await collector.collect(request(target,scan='fee-correction',budget=2),context)
            assert len(financial())==2
    asyncio.run(scenario())


def test_background_worker_catches_up_once_and_read_callbacks_do_not_recursively_download_activities():
    async def scenario():
        async with database() as (journal,target,sessions,context,selection):
            source=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
            async with sessions() as session:
                await session.execute(re.search(r'CREATE TABLE IF NOT EXISTS broker_option_lifecycle_evidence \([\s\S]*?;',source).group())
            adapter,backend,calls=await connect(context,journal,selection,{None:page('native-1'),'native-1':b'[]'})
            context.active_adapter().decode_option_event=adapter.decode_option_event
            context.active_adapter().read_option_order_evidence=adapter.read_option_order_evidence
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
            actor=RunnerOptionActivityWorker(context,RunnerOptionActivityBackfill(journal),RunnerOptionActivityInterpreter(journal),None)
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
                second=await asyncio.wait_for(completed.get(),5)
                assert 'backfill' in first and 'backfill' not in second and len(calls)==2
                assert len(actor.timers)==3, 'Restart must restore actual saved calendar boundaries without periodic calendar queries'
                await adapter._handle_native_trade_update(CapturedTradeFrame(RAW,backend.raw_handler))
                next_result=await asyncio.wait_for(completed.get(),5)
                await asyncio.wait_for(completed.get(),5)
                assert 'backfill' in next_result and len(calls)==4
                # This uses the same trusted sink as native order/account
                # reads, whose READ provenance must never become another PUSH.
                await adapter._option_evidence_handler(OptionRawEvent(context.scope(target),'opaque-read',b'{}'))
                await asyncio.sleep(.05)
                assert len(calls)==4 and completed.empty()
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                async with sessions() as session:
                    await session.execute('DELETE FROM broker_option_lifecycle_evidence WHERE account_key=:key',dict(key=native_scope.execution_target))
    asyncio.run(scenario())
