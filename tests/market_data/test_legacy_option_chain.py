import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from algo_trader_broker_sdk.options import (
    BrokerOptionBinding, ContractPage, OptionContract, OptionContractKey, OptionMarketSnapshot, OptionQuote,
    QualificationBatch, QualificationResult, option_contract_id,
)
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from fastapi import FastAPI

from src.market_data import legacy_option_chain
from src.market_data.routes.market import router


TARGET = ExecutionTarget(account_id='fixture', broker='IBKR', environment='PAPER', profile_id='fixture', expected_generation=1)
CLOCK = '2026-12-04T20:45:00Z'


class NativeMarket:
    def __init__(self):
        self.runner = SimpleNamespace(current_option_context=AsyncMock(return_value=TARGET), guard_option_context=AsyncMock())
        self.expiry = (datetime.now(UTC).date() + timedelta(days=7)).isoformat()
        keys = [OptionContractKey('QQQ', self.expiry, side, str(strike), 'USD', 100, 'AMERICAN', 'PHYSICAL',
                                  'STANDARD_100_SHARES') for strike in (648, 649, 650) for side in ('C', 'P')]
        self.contracts = tuple(OptionContract(option_contract_id(key), key, None, None, None, 'UNKNOWN') for key in keys)
        self.bindings = tuple(BrokerOptionBinding('fixture', '1', 'paper', TARGET.account_id, contract.canonical_id,
            str(index + 1), f'QQQ {index + 1}', 'SMART', CLOCK, 'fixture') for index, contract in enumerate(self.contracts))
        self.catalog = ContractPage(self.contracts, None, True, CLOCK, bindings=self.bindings, checked_candidates=6,
                                    unverified_candidates=0)
        self.qualifications = ()
        self.reads = []
        self.snapshot = AsyncMock(side_effect=self.make_snapshot)

    async def underlying_snapshot(self, query):
        return UnderlyingSnapshot(context=TARGET, underlying=query.underlying, bid='648', ask='650', last='649',
            as_of=CLOCK, observed_at=CLOCK, source='IBKR:native_stock_market', feed='IBKR_LIVE', price_quality='CURRENT',
            bid_size='10', ask_size='10', quote_time_basis='PROVIDER_QUOTE')

    @staticmethod
    def make_snapshot(bindings, *, book=True):
        quotes = tuple(OptionQuote(binding.canonical_id, '1' if book else None, '1.1' if book else None,
            10 if book else None, 10 if book else None, CLOCK, CLOCK, 'IBKR', 'IBKR_LIVE',
            'RESEARCH_ONLY' if book else 'MISSING', TARGET.account_id,
            None, None, None, None, None, None, None, 40, None, oi_observed_at=CLOCK) for binding in bindings)
        return OptionMarketSnapshot('fixture', quotes, (), True, 0, CLOCK)

    async def native_read(self, request, method):
        self.reads.append((method, request))
        if method == 'list_option_contracts':
            if request.expirations_only:
                return ContractPage((), None, True, CLOCK, listed_expirations=(self.expiry,))
            assert request.strike_center == '649' and request.strike_page == 0
            return self.catalog
        if method == 'qualify_option_contracts':
            return QualificationBatch(self.qualifications, CLOCK)
        if method == 'option_capabilities':
            return dict(default_feed='IBKR_LIVE', feeds=['IBKR_LIVE'])
        if method == 'option_snapshot':
            assert request.purpose == 'RESEARCH' and request.prefer_closed_reference
            return await self.snapshot(request.bindings)
        pytest.fail(f'Unexpected native read {method}')


def make_app(market):
    app = FastAPI()
    app.state.option_market_service = market
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    return app


@pytest.mark.asyncio
async def test_sdk_keeps_verified_rows_and_explains_qualification_and_quote_gaps():
    market = NativeMarket()
    market.catalog = ContractPage(market.contracts, None, True, CLOCK, checked_candidates=6)
    market.qualifications = (QualificationResult(market.contracts[0].canonical_id, 'NOT_FOUND', None, None,
        ('OPTION_CONTRACT_NOT_FOUND',)),) + tuple(QualificationResult(contract.canonical_id, 'EXACT', binding, contract, ())
        for binding, contract in zip(market.bindings[1:], market.contracts[1:], strict=True))

    async def snapshot(bindings):
        good = market.make_snapshot(bindings[2:])
        stats_only = market.make_snapshot(bindings[1:2], book=False)
        return OptionMarketSnapshot('partial', stats_only.quotes + good.quotes, (bindings[0].canonical_id,), False, 0, CLOCK)

    market.snapshot.side_effect = snapshot
    sdk = MarketDataServiceClient('http://market.test', transport=httpx.ASGITransport(app=make_app(market)))
    try:
        response = await sdk.fetch_option_chain(symbol='qqq', strike_count=1)
    finally:
        await sdk.aclose()
    assert response.symbol == 'QQQ' and response.selected_expiries == [market.expiry.replace('-', '')]
    assert response.complete is False and len(response.contracts) == 5
    assert [(item['stage'], item['strike'], item['right'], item['code']) for item in response.contract_errors] == [
        ('qualification', 648, 'C', 'OPTION_CONTRACT_NOT_FOUND'), ('snapshot', 648, 'P', 'QUOTE_MISSING'),
        ('snapshot', 649, 'C', 'QUOTE_BBO_UNAVAILABLE')]
    assert response.contracts[0]['snapshot'] == {}
    assert response.contracts[1]['snapshot']['callOpenInterest'] == 40 and 'bid' not in response.contracts[1]['snapshot']
    assert response.contracts[2]['snapshot']['bid'] == 1 and response.contracts[2]['snapshot']['quote_at'] == CLOCK
    assert len(response.notes) == 3


@pytest.mark.asyncio
async def test_slow_quote_batch_keeps_other_batches_under_the_shared_deadline(monkeypatch):
    market = NativeMarket()
    monkeypatch.setattr(legacy_option_chain, 'CHAIN_READ_SECONDS', 1.2)
    monkeypatch.setattr(legacy_option_chain, 'QUOTE_BATCH_SIZE', 2)
    cancelled = asyncio.Event()

    async def snapshot(bindings):
        if bindings[0] == market.bindings[0]:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return market.make_snapshot(bindings)

    market.snapshot.side_effect = snapshot
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(market)), base_url='http://market.test') as client:
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ', strike_count=1))
    assert response.status_code == 200 and cancelled.is_set()
    payload = response.json()
    assert len(payload['contracts']) == 6 and payload['complete'] is False
    assert sum(bool(row['snapshot']) for row in payload['contracts']) == 4
    assert [item['code'] for item in payload['contract_errors']] == ['QUOTE_DEADLINE_EXCEEDED'] * 2


@pytest.mark.asyncio
async def test_catalog_only_reports_unverified_candidates_without_requesting_quotes():
    market = NativeMarket()
    market.catalog = ContractPage(market.contracts[:4], None, False, CLOCK, bindings=market.bindings[:4],
                                  checked_candidates=6, unverified_candidates=1, next_strike_page=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(market)), base_url='http://market.test') as client:
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ', include_quotes='false'))
    assert response.status_code == 200
    payload = response.json()
    assert payload['unverified_candidates'] == 1 and payload['complete'] is False
    assert len(payload['contracts']) == 4 and all(row['snapshot'] == {} for row in payload['contracts'])
    assert payload['contract_errors'] == [] and {method for method, _ in market.reads} == {'list_option_contracts'}


@pytest.mark.asyncio
async def test_closed_stock_history_can_center_catalog_with_its_original_clock():
    market = NativeMarket()
    unavailable = OptionDomainError('UNDERLYING_QUOTE_MISSING', 'Fixture has no stock snapshot')
    market.underlying_snapshot = AsyncMock(side_effect=unavailable)
    market.underlying_research_reference = AsyncMock(side_effect=unavailable)

    async def history(query):
        return dict(query.model_dump(), bars=[dict(time=query.time_from, open='648', high='650', low='647',
            close='649', volume=None)], source='IBKR:native_stock_market', observed_at=query.time_to, coverage='PARTIAL')

    market.underlying_history = AsyncMock(side_effect=history)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(market)), base_url='http://market.test') as client:
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ', include_quotes='false'))
    assert response.status_code == 200
    payload = response.json()
    assert payload['underlying']['reference_price'] == 649 and payload['live_data'] is False
    snapshot = payload['underlying']['snapshot']
    assert snapshot['as_of'] == market.underlying_history.await_args.args[0].time_from
    assert snapshot['price_quality'] == 'HISTORICAL_CLOSE' and 'bid' not in snapshot and 'ask' not in snapshot


@pytest.mark.asyncio
async def test_no_verified_catalog_returns_service_unavailable():
    market = NativeMarket()
    market.catalog = ContractPage((), None, False, CLOCK, checked_candidates=2, unverified_candidates=2)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(market)), base_url='http://market.test') as client:
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ'))
    assert response.status_code == 503
    market.snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_alpaca_uses_native_catalog_pages_and_exact_contract_reads():
    market = NativeMarket()
    target = TARGET.model_copy(update={'broker': 'ALPACA'})
    market.runner.current_option_context.return_value = target
    market.bindings = tuple(replace(binding, broker_contract_id=f'alpaca-{index}')
                            for index, binding in enumerate(market.bindings))
    market.qualifications = tuple(QualificationResult(contract.canonical_id, 'EXACT', binding, contract, ())
        for binding, contract in zip(market.bindings, market.contracts, strict=True))

    async def underlying(query):
        return (await NativeMarket.underlying_snapshot(market, query)).model_copy(update={
            'context': target, 'source': 'ALPACA:native_stock_market', 'feed': 'IEX',
        })

    async def native_read(request, method):
        market.reads.append((method, request))
        if method == 'list_option_contracts':
            if request.expirations_only:
                return ContractPage(market.contracts[:1], 'provider-cursor', False, CLOCK)
            assert request.strike_min and request.strike_max
            if request.cursor is None:
                return ContractPage(market.contracts[:3], 'provider-cursor', False, CLOCK)
            assert request.cursor == 'provider-cursor'
            return ContractPage(market.contracts[3:], None, True, CLOCK)
        if method == 'qualify_option_contracts':
            ids = {item.canonical_id for item in request.contracts}
            return QualificationBatch(tuple(item for item in market.qualifications if item.canonical_id in ids), CLOCK)
        if method == 'option_capabilities':
            return dict(default_feed='INDICATIVE', feeds=['INDICATIVE', 'OPRA'])
        assert method == 'option_snapshot' and request.feed == 'INDICATIVE'
        snapshot = market.make_snapshot(request.bindings)
        return replace(snapshot, quotes=tuple(replace(quote, provider='ALPACA', feed='INDICATIVE')
                                             for quote in snapshot.quotes))

    market.underlying_snapshot = underlying
    market.native_read = native_read
    selector = f'{market.expiry}|649|P'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(market)), base_url='http://market.test') as client:
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ', strike_count=1))
        assert response.status_code == 200
        payload = response.json()
        assert payload['provider'] == 'ALPACA' and payload['feed'] == 'INDICATIVE'
        assert payload['live_data'] is False and len(payload['contracts']) == 6
        assert payload['contracts'][0]['snapshot']['quote_at'] == CLOCK
        assert 'conId' not in payload['contracts'][0]
        assert any(req.cursor for method, req in market.reads if method == 'list_option_contracts')

        market.reads.clear()
        response = await client.get('/market/options/chain', params=dict(symbol='QQQ', contract=selector))
        assert response.status_code == 200
        [contract] = response.json()['contracts']
        assert (contract['strike'], contract['right']) == (649, 'P')
        assert [method for method, _ in market.reads] == ['qualify_option_contracts', 'option_capabilities', 'option_snapshot']

        response = await client.get('/market/options/snapshot',
                                    params=dict(symbol='QQQ', expiry=market.expiry, strike=649, right='P'))
        assert response.status_code == 200
        assert response.json()['snapshot'] == contract['snapshot']
        assert response.json()['contract']['canonical_id'] == contract['canonical_id']
