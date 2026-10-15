import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.reference_collection import LocalReferenceQuery, LocalReferenceEvidence
from src.broker_runner.options_references import read_references, configured_collector
from src.market_data.model_inputs import BrokerModelReferenceSource
from src.options_service.model_inputs import LocalModelSource


def query():
    spec=json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    return LocalReferenceQuery(context=ExecutionTarget.model_validate(spec['execution_target']),underlying='SPY',through='2026-10-16')


def documents(q):
    from datetime import datetime, timezone
    now=datetime.now(timezone.utc).isoformat()
    common=dict(schema='option.reference-input/v1',provider_connection_id=q.context.profile_id,
        entitlement_scope=account_key(q.context),underlying='SPY',source_url='https://source.example/data',source_revision='test-only',
        checked_at=now,valid_from='2026-10-14T00:00:00Z',valid_to='2026-10-17T00:00:00Z',coverage_complete=False)
    return [dict(common,dataset_kind='RATES',rate_as_of=now,compounding='CONTINUOUS',day_count='ACT_365F',rate_points=[dict(tenor_seconds=365*86400,zero_rate='0.03')]),
        dict(common,dataset_kind='DIVIDENDS'),dict(common,dataset_kind='TRADING_CALENDAR',sessions=[dict(trade_date='2026-10-16',closed=False,open_at='2026-10-16T13:30:00Z',option_last_trade_at='2026-10-16T20:15:00Z')])]


@pytest.mark.asyncio
async def test_local_provider_guard_and_scope_without_cloud_transport():
    q=query(); collector=SimpleNamespace(collect=AsyncMock(return_value=dict(documents=documents(q),provenance=dict(environment='local'))))
    collector.for_adapter=lambda adapter:collector
    active=object()
    runtime=SimpleNamespace(guard=AsyncMock(return_value=(active,'native')))
    # Normalize defaults before hashing the evidence wire.
    from ati_shared_sdk.common.options.reference_inputs import OptionReferenceInput
    collector.collect.return_value['documents']=[OptionReferenceInput.model_validate(d).model_dump(mode='json',by_alias=True) for d in documents(q)]
    evidence=await read_references(collector,runtime,q)
    assert runtime.guard.await_count==2 and evidence.execution_authority is False
    collector.collect.assert_awaited_once_with(q.context.profile_id,account_key(q.context),'SPY',q.through)
    runner=SimpleNamespace(option_reference_inputs=AsyncMock(return_value=evidence))
    records,pins,provenance=await BrokerModelReferenceSource().acquire(SimpleNamespace(runner=runner),
        SimpleNamespace(context=q.context,legs=[SimpleNamespace(contract=SimpleNamespace(underlying='SPY',expiry='2026-10-16'))]))
    assert set(pins)=={'RATES','DIVIDENDS','TRADING_CALENDAR'}
    assert records['RATES'][0]['available_at']==evidence.observed_at and provenance['environment']=='local'
    corrupted=evidence.model_dump(mode='json',by_alias=True);corrupted['query']['context']['account_id']='another-account'
    with pytest.raises(ValueError,match='MODEL_INPUT_SOURCE_MISMATCH'):LocalReferenceEvidence.model_validate(corrupted)
    runtime.guard.side_effect=[(active,'native'),OptionDomainError('EXECUTION_TARGET_CHANGED','reconnected')]
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):await read_references(collector,runtime,q)


def test_default_model_source_does_not_require_a_file_or_cloud_configuration():
    assert LocalModelSource().content_sha256 is None
    assert configured_collector({'CLOUD_REDIS_URL':'redis://not-local','ALPACA_KEY':'not-a-local-key'}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('feed', ['UNKNOWN', 'IBKR_FROZEN', 'IBKR_DELAYED'])
async def test_model_reads_quotes_together_after_runner_references_and_rejects_non_live_feed(feed):
    import asyncio
    from datetime import datetime, timezone
    q = query(); order = []; both_started = asyncio.Event()
    source = BrokerModelReferenceSource()
    async def references(*args):
        order.append('references')
        return {}, {}, {}
    source.acquire = references
    async def read(kind):
        assert order[0] == 'references'
        order.append(kind)
        if len(order) == 3: both_started.set()
        await asyncio.wait_for(both_started.wait(), 1)
        if kind == 'options': return SimpleNamespace(quotes=[])
        from ati_shared_sdk.common.options.canonical import utc_string
        now = utc_string(datetime.now(timezone.utc))
        return dict(context=q.context.model_dump(mode='json'), underlying=q.underlying,
            bid='600', ask='601', last=None, bid_size='1', ask_size='1', as_of=now, observed_at=now,
            feed=feed, source=q.context.broker+':native_stock_market', price_quality='CURRENT', quote_time_basis='PROVIDER_SNAPSHOT')
    service = SimpleNamespace(snapshot=lambda _: read('options'), underlying_snapshot=lambda _: read('underlying'))
    request = SimpleNamespace(context=q.context, legs=[SimpleNamespace(contract=SimpleNamespace(underlying=q.underlying))], market_query=lambda: None)
    with pytest.raises(OptionDomainError, match='UNDERLYING_QUOTE_MISSING'):
        await source.read(service, request)
    assert set(order[1:]) == {'options', 'underlying'}


@pytest.mark.asyncio
@pytest.mark.parametrize('elapsed_ms', [3000, 3001])
async def test_expired_model_calculation_is_typed_http_error_without_extending_quotes(monkeypatch, elapsed_ms):
    from datetime import datetime, timedelta, timezone
    import httpx
    from fastapi import FastAPI
    from ati_shared_sdk.common.options.canonical import utc_string
    from ati_shared_sdk.common.options.http_errors import option_error_response
    from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from ati_shared_sdk.common.options.valuation import OptionValuationRequest
    from src.market_data.routes.options import router
    from src.market_data import model_inputs as module

    spec = json.loads((Path(__file__).parents[1]/'orders/fixtures/options-journal.json').read_text())['spec']
    q = OptionModelInputQuery(context=spec['execution_target'], legs=spec['legs'], bindings=spec['bindings'],
        purpose='ENTRY', feed='OPRA', max_age_ms=3000, max_leg_skew_ms=1000, groups=1, risk_budget_cash='1000')
    started = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    at = utc_string(started)
    class Clock:
        current = started
        @classmethod
        def now(cls, tz): return cls.current
    monkeypatch.setattr(module, 'datetime', Clock)
    monkeypatch.setattr(module, 'qualify', lambda *args: {'pin': {}})
    def request_for(context, contract, now, policy, budget, quantity):
        return OptionValuationRequest(contract=contract, underlying_price='600', valuation_at=now, target_at=now,
            last_trade_at=contract.expiry+'T20:00:00Z', sigma=None, iv_source=None, iv_as_of=None,
            rate_curve=[dict(tenor_seconds=31536000, zero_rate='0.03')], curve_as_of=at, curve_version='test',
            dividends=[], dividend_coverage_complete=True, dividend_coverage_from=at,
            dividend_coverage_to=contract.expiry+'T20:00:00Z', dividend_version='test', calendar_version='test',
            tolerance=dict(net_tick='0.01', risk_budget_cash=budget, contract_quantity=quantity), compute_greeks=False)
    monkeypatch.setattr(module, 'request_for', request_for)
    def inversion(*args, **kwargs):
        Clock.current = started+timedelta(milliseconds=elapsed_ms)
        return SimpleNamespace(sigma='0.2', reason_codes=[])
    monkeypatch.setattr(module, 'implied_volatility', inversion)
    source = BrokerModelReferenceSource()
    source.acquire = AsyncMock(return_value=({}, {}, {}))
    quotes = [SimpleNamespace(contract_id=leg.contract.contract_id, bid='1', ask='2', as_of=at,
        provider='ALPACA', feed='OPRA') for leg in q.legs]
    market = SimpleNamespace(quotes=quotes, snapshot_hash='a'*64, expires_at=utc_string(started+timedelta(seconds=3)))
    native = dict(context=q.context.model_dump(mode='json'), underlying='SPY', bid='600', ask='600.01',
        last=None, bid_size='10', ask_size='10', as_of=at, observed_at=at, feed='SIP',
        source='ALPACA:native_stock_market', price_quality='CURRENT', quote_time_basis='PROVIDER_SNAPSHOT')
    service = SimpleNamespace(snapshot=AsyncMock(return_value=market), underlying_snapshot=AsyncMock(return_value=native),
        runner=SimpleNamespace(guard_option_context=AsyncMock()))
    service.model_inputs = lambda query: source.read(service, query)
    app = FastAPI(); app.state.option_market_service = service
    app.state.options_service_auth = OptionServiceAuth({'options': 'o'*32})
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://market') as client:
        result = await client.post('/internal/options/v1/model-inputs', json=q.model_dump(mode='json'),
            headers={'Authorization': 'Bearer '+'o'*32})
    assert result.status_code == 409, result.text
    assert result.json()['error']['code'] == 'MODEL_INPUT_STALE'
    assert market.expires_at == utc_string(started+timedelta(seconds=3))
    assert all(quote.as_of == at for quote in quotes)


@pytest.mark.asyncio
@pytest.mark.parametrize('first_ms,second_ms,feed,error,reads', [
    (0, 1500, 'SIP', None, 2),
    (500, 1500, 'SIP', None, 1),
    (0, 0, 'SIP', 'MODEL_QUOTE_TIME_SKEW', 2),
    (0, 2601, 'SIP', 'MODEL_QUOTE_TIME_SKEW', 2),
    (0, 1500, 'IBKR_FROZEN', 'UNDERLYING_QUOTE_MISSING', 2),
    (2601, 1500, 'SIP', 'MODEL_QUOTE_TIME_SKEW', 1),
])
async def test_model_resamples_older_underlying_once_without_retiming(first_ms, second_ms, feed, error, reads):
    from datetime import datetime, timedelta, timezone
    from ati_shared_sdk.common.options.canonical import utc_string
    from src.market_data.model_inputs import read_aligned_quotes
    reference = query()
    start = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    def stamp(ms): return utc_string(start + timedelta(milliseconds=ms))
    def native(ms, feed='SIP'):
        return dict(context=reference.context.model_dump(mode='json'), underlying='SPY', bid='600', ask='600.01',
            last=None, bid_size='10', ask_size='10', as_of=stamp(ms), observed_at=stamp(ms), feed=feed,
            source='ALPACA:native_stock_market', price_quality='CURRENT', quote_time_basis='PROVIDER_SNAPSHOT')
    option = SimpleNamespace(contract_id='fixed-leg', bid='1', ask='2', as_of=stamp(1500))
    market = SimpleNamespace(quotes=[option])
    service = SimpleNamespace(snapshot=AsyncMock(return_value=market),
        underlying_snapshot=AsyncMock(side_effect=[native(first_ms), native(second_ms, feed)]))
    request = SimpleNamespace(context=reference.context, max_leg_skew_ms=1000,
        legs=[SimpleNamespace(contract=SimpleNamespace(underlying='SPY', contract_id='fixed-leg'))], market_query=lambda: None)
    if error:
        with pytest.raises(OptionDomainError, match=error): await read_aligned_quotes(service, request)
    else:
        actual_market, actual_native = await read_aligned_quotes(service, request)
        assert actual_market is market
        assert actual_native.as_of == stamp(second_ms if reads == 2 else first_ms)
    assert service.underlying_snapshot.await_count == reads
    service.snapshot.assert_awaited_once()
    assert option.as_of == stamp(1500)
