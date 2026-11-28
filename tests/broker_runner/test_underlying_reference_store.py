"""Reference retention has its own storage and never invokes entry readiness."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery
from src.broker_runner.underlying_reference_store import UnderlyingReferenceStore


def quote(**updates):
    target=ExecutionTarget(account_id='synthetic-account',broker='IBKR',environment='PAPER',
        profile_id='synthetic-profile',expected_generation=1)
    data=dict(context=target,underlying='QQQ',bid='600',ask='600.1',last=None,bid_size='1',ask_size='2',
        as_of='2026-11-13T21:59:00Z',observed_at='2026-11-13T21:59:01Z',source='IBKR:native_stock_market',
        feed='IBKR_LIVE',price_quality='CURRENT',quote_time_basis='PROVIDER_SNAPSHOT')
    return UnderlyingSnapshot.model_validate({**data,**updates})


def query(generation=2):
    return UnderlyingResearchQuery(context=quote().context.model_copy(update={'expected_generation':generation}),underlying='QQQ')


class SourceDatabase:
    """Transaction-shaped source rows shared across reconstructed store objects."""
    def __init__(self):self.rows={}

    @asynccontextmanager
    async def session(self):yield self

    async def execute(self,sql,params=None):
        params=params or {}
        if sql.startswith('CREATE TABLE'):return N()
        key=(params['key'],params['symbol'])
        if sql.startswith('INSERT IGNORE'):
            self.rows.setdefault((*key,params['hash']),dict(params))
            return N()
        rows=[row for token,row in self.rows.items() if token[:2]==key]
        if 'raw_hash=:hash' in sql:rows=[row for row in rows if row['hash']==params['hash']]
        else:rows.sort(key=lambda row:(row['source'],row['observed'],row['hash']),reverse=True)
        result=dict(raw_payload=rows[0]['raw'],raw_hash=rows[0]['hash']) if rows else None
        return N(mappings=lambda:N(first=lambda:result))


@pytest.mark.asyncio
async def test_empty_partial_and_out_of_order_reads_cannot_replace_complete_original_source():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    original=quote()
    assert await store.retain(original)
    assert not await store.retain(quote(bid=None,ask=None,last='601'))
    assert not await store.retain(quote(ask=None))
    assert await store.retain(quote(as_of='2026-11-13T21:00:00Z',observed_at='2026-11-13T22:00:00Z'))
    restarted=UnderlyingReferenceStore(db.session)
    value=await restarted.latest(query())
    assert value.observation==original and value.observation.context.expected_generation==1
    assert value.query.context.expected_generation==2 and value.observation.observed_at==original.observed_at
    assert len(db.rows)==2


@pytest.mark.asyncio
async def test_failed_history_cooldown_never_hides_new_passively_saved_live_bbo():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    load=AsyncMock(return_value=None)
    with pytest.raises(OptionDomainError,match='UNDERLYING_QUOTE_MISSING'):await store.read(query(),load)
    with pytest.raises(OptionDomainError,match='last bounded historical read'):await store.read(query(),load)
    assert load.await_count==1
    await store.retain(quote())
    assert (await store.read(query(),load)).observation==quote()
    assert load.await_count==1


@pytest.mark.asyncio
async def test_ten_callers_share_one_history_and_cancellation_does_not_cancel_source_owner():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    started,release=asyncio.Event(),asyncio.Event()
    async def load():
        started.set();await release.wait()
        return quote(feed='IBKR_HISTORICAL_BID_ASK',price_quality='FROZEN',quote_time_basis='PROVIDER_QUOTE')
    native=AsyncMock(side_effect=load)
    tasks=[asyncio.create_task(store.read(query(),native)) for _ in range(10)]
    await started.wait();tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):await tasks[0]
    release.set();values=await asyncio.gather(*tasks[1:])
    assert native.await_count==1 and len({v.observation_hash for v in values})==1
    await asyncio.sleep(0)
    assert store.pending=={}


@pytest.mark.asyncio
async def test_source_shutdown_waits_for_native_cancellation_cleanup():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    started,cleanup=asyncio.Event(),asyncio.Event()
    async def load():
        try:started.set();await asyncio.Event().wait()
        finally:cleanup.set()
    caller=asyncio.create_task(store.read(query(),load))
    await started.wait();await store.aclose()
    assert cleanup.is_set() and store.pending=={}
    with pytest.raises(asyncio.CancelledError):await caller


@pytest.mark.asyncio
async def test_tampered_retained_bytes_fail_closed():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    await store.retain(quote())
    next(iter(db.rows.values()))['raw']=b'{}'
    with pytest.raises(OptionDomainError,match='CONTENT_HASH_CONFLICT'):await store.latest(query())


@pytest.mark.asyncio
async def test_bounded_history_deadline_cleans_native_owner_then_throttles_only_history(monkeypatch):
    import src.broker_runner.underlying_reference_store as module
    timeout=asyncio.timeout
    monkeypatch.setattr(module.asyncio,'timeout',lambda _:timeout(.01))
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    cleanup=asyncio.Event()
    async def load():
        try:await asyncio.Event().wait()
        finally:cleanup.set()
    with pytest.raises(OptionDomainError,match='bounded read budget'):await store.read(query(),load)
    assert cleanup.is_set()
    await store.retain(quote())
    assert (await store.read(query(),AsyncMock(side_effect=AssertionError('No new historical request')))).observation==quote()


@pytest.mark.asyncio
async def test_old_paired_book_refreshes_from_real_ticks_and_keeps_original_time():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    await store.retain(quote())
    minimum = datetime.fromisoformat('2026-11-16T20:45:00+00:00')
    recent = quote(as_of='2026-11-16T20:59:00Z',observed_at='2026-11-16T21:02:00Z',
        feed='IBKR_HISTORICAL_BID_ASK',price_quality='FROZEN',quote_time_basis='PROVIDER_QUOTE')
    load = AsyncMock(return_value=recent)
    refreshed = await store.read(query(),load,minimum_source_at=minimum)
    assert refreshed.observation == recent and refreshed.source_kind == 'HISTORICAL_BID_ASK'
    assert (await store.read(query(),load,minimum_source_at=minimum)).observation == recent
    load.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_returning_only_an_older_session_remains_ineligible():
    db=SourceDatabase();store=UnderlyingReferenceStore(db.session)
    await store.retain(quote())
    load = AsyncMock(return_value=quote(feed='IBKR_HISTORICAL_BID_ASK',price_quality='FROZEN',
        quote_time_basis='PROVIDER_QUOTE'))
    with pytest.raises(OptionDomainError,match='UNDERLYING_REFERENCE_STALE'):
        await store.read(query(),load,minimum_source_at=datetime.fromisoformat('2026-11-16T20:45:00+00:00'))
    assert len(db.rows) == 1


@pytest.mark.parametrize('now,expected',[
    ('2026-11-27T16:00:00+00:00','2026-11-27T15:45:00+00:00'),
    ('2026-11-28T01:00:00+00:00','2026-11-27T17:45:00+00:00'),
    ('2026-11-30T13:00:00+00:00','2026-11-27T17:45:00+00:00'),
])
def test_research_reference_follows_the_actual_latest_stock_session(now,expected):
    from src.broker_runner.option_underlying_routes import stock_reference_floor
    assert stock_reference_floor(datetime.fromisoformat(now)) == datetime.fromisoformat(expected)


def test_historical_book_uses_newest_real_pair_including_timezone_aware_wire_rows():
    from dataclasses import replace
    from algo_trader_broker_sdk import HistoricalTickBidAsk, dataclass_to_payload
    from src.broker_runner.option_underlying_routes import latest_historical_stock_book

    observed = datetime.fromisoformat('2026-11-28T01:00:00+00:00')
    original = HistoricalTickBidAsk(datetime.fromisoformat('2026-11-27T21:59:56+00:00'),650.50,650.80,80,40)
    native_wire = replace(original,time=datetime.fromisoformat('2026-11-27T21:59:57+00:00'),bid_price=650.62)
    incomplete = replace(original,time=datetime.fromisoformat('2026-11-27T21:59:58+00:00'),ask_size=0)
    naive = replace(original,time=datetime.fromisoformat('2026-11-27T21:59:59'))
    latest = latest_historical_stock_book(query(),[incomplete,dataclass_to_payload(native_wire),naive,original],observed)
    assert (latest.as_of,latest.bid,latest.ask,latest.bid_size,latest.ask_size) == (
        '2026-11-27T21:59:57Z','650.62','650.8','80','40')


def test_runner_schema_matches_committed_install_schema():
    from pathlib import Path
    from src.broker_runner.underlying_reference_store import SCHEMA
    assert SCHEMA+';' in (Path(__file__).parents[2]/'data/algo_trader.sql').read_text()
