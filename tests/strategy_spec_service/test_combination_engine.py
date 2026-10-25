"""Real Bundle -> SPEC conversion -> shared Workflow/Risk/EE/accounting replay.

Only MarketData transport is synthetic. No live service or credentials are used.
"""
import asyncio
import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.execution_templates import RUN_TEMPLATE_DEFAULT
from ati_shared_sdk.common.historical_runtime import prepared as kernel
from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse
from ati_shared_sdk.common.schemas import StrategyPackageBundle
from src.strategy_spec_service import combination_engine
from src.strategy_spec_service.combination_calendar import CashEquityCalendar
from src.strategy_spec_service.combination_engine import LocalCombinationReplayEngine
from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
from src.strategy_spec_service.service import StrategySpecService

UTC = timezone.utc
DAY = date(2026, 10, 16)


def bundle():
    return StrategyPackageBundle.model_validate_json((Path(__file__).parent/'fixtures/report_qqq_bundle.json').read_text())


async def fixture(monkeypatch, *, enabled=True):
    monkeypatch.setattr(combination_engine, 'REPORT_HISTORICAL_PARITY_VERIFIED', enabled)
    calendar = CashEquityCalendar()
    session = await calendar.session(DAY)
    selected = session.session_open + timedelta(minutes=20)
    rows = []
    day = DAY - timedelta(days=15)
    while day <= DAY:
        cash = await calendar.session(day)
        if not cash.closed:
            # Include explicit premarket causal context; never silently trim it.
            stamp = cash.session_open - timedelta(minutes=30)
            while stamp < cash.session_close:
                rows.append({'timestamp': stamp + timedelta(minutes=5), 'start': stamp,
                             'end': stamp + timedelta(minutes=5), 'is_closed': None,
                             'open': 100., 'high': 102., 'low': 99., 'close': 101., 'volume': 100.})
                stamp += timedelta(minutes=5)
        day += timedelta(days=1)
    async def fetch(**kwargs):
        selected_rows = [bar for bar in rows if kwargs['start'] <= bar['timestamp'] <= kwargs['end']]
        return MarketDataRangeResponse(symbol=kwargs['symbol'], timeframe=kwargs['timeframe'],
                                       count=len(selected_rows), items=selected_rows)
    client = SimpleNamespace(fetch_historical=AsyncMock(side_effect=fetch))
    # This method only transforms models; deliberately construct no service clients.
    spec_service = object.__new__(StrategySpecService)
    engine = LocalCombinationReplayEngine(workflow_builder=spec_service._build_workflow_definition,
        market_data_client_provider=lambda: client, kernel=kernel, calendar=calendar,
        clock=lambda: session.session_close+timedelta(minutes=5))
    args = {'bundle': bundle(), 'execution': copy.deepcopy(RUN_TEMPLATE_DEFAULT.defaults_by_run_type['backtest']['execution']),
            'instrument': {'conId': 265598, 'symbol': 'QQQ', 'secType': 'STK', 'currency': 'USD'},
            'instrument_id': 'conid:265598', 'symbol': 'QQQ', 'selected_at': selected, 'calendar': session.payload(),
            'instrument_spec': {'conId': 265598, 'instrumentId': 'conid:265598', 'symbol': 'QQQ', 'secType': 'STK',
                                'currency': 'USD', 'pointValue': 1, 'tickSize': .01,
                                'source': 'broker-contract-details', 'observedAt': session.session_open.isoformat()}}
    return engine, args, client


@pytest.mark.asyncio
async def test_real_frozen_bundle_reaches_real_sdk_with_fee_risk_ee_and_no_warmup_scoring(monkeypatch):
    engine, args, client = await fixture(monkeypatch)
    capability = engine.capability(args['bundle'], args['execution'])
    assert capability.available, capability.reason
    instance = await engine.prepare_instance(**args)
    frozen = json.loads(instance.payload_json)
    assert frozen['workflow']['runtimeSpecs']['eeSpec']['schemaVersion'] == 'strategy-exit-lifecycle.v3'
    assert frozen['workflow']['runtimeSpecs']['riskSpec']['schemaVersion'] == 'strategy-risk-overlay.v3'
    assert frozen['workflow']['executionProfile']['mode'] == 'backtest'
    assert frozen['execution'] == RUN_TEMPLATE_DEFAULT.defaults_by_run_type['backtest']['execution']
    assert frozen['execution']['feeProfileId'] == 'fee_profile.ibkr_default.v1'
    assert len(frozen['bars']) == 74 and len(frozen['warmup_bars']) > 15
    assert any(datetime.fromisoformat(bar['timestamp']).astimezone(UTC).hour == 13
               for bar in frozen['warmup_bars'])
    result = await asyncio.to_thread(engine.run_prepared, instance, cancelled=threading.Event())
    assert result['complete'] and result['positionFlat']
    assert result['processedBars'] == 74
    assert result['tradeCount'] == 1 and result['closedLotCount'] == 1
    assert Decimal(result['fees']) > 0
    assert abs(Decimal(result['grossRealizedPnl'])-Decimal(result['fees'])-Decimal(result['netRealizedPnl'])) < Decimal('.000001')
    assert all(datetime.fromisoformat(trade['entryTime']) > args['selected_at'] for trade in result['trades'])
    assert all(datetime.fromisoformat(trade['exitTime']) <= datetime.fromisoformat(args['calendar']['sessionClose'])
               for trade in result['trades'])
    assert client.fetch_historical.call_args.kwargs['schedule_backfill'] is True
    assert instance.manifest['history']['sourceSessionPolicy'] == 'preserve-returned-causal-context'
    assert instance.manifest['history']['adjustmentView'] == 'provider-unspecified'
    assert (await engine.prepare_instance(**args)).manifest == instance.manifest
    # Same frozen inputs run the exact public SDK entrypoint with identical facts.
    direct = await asyncio.to_thread(kernel.run_prepared, **frozen,
        expected_manifest={key: instance.manifest[key] for key in ('preparedHash','engineDigest','engineVersion')})
    assert result['trades'] == direct['trades']
    assert result['netPnl'] == direct['netPnl'] and result['roundCount'] == direct['roundCount']


@pytest.mark.asyncio
async def test_unverified_gate_and_missing_projection_do_not_enable_or_read_history(monkeypatch):
    engine, args, client = await fixture(monkeypatch, enabled=False)
    assert not engine.capability(args['bundle'], args['execution']).available
    with pytest.raises(ReportInputsUnavailable, match='UNVERIFIED'):
        await engine.prepare_instance(**args)
    client.fetch_historical.assert_not_called()
    monkeypatch.setattr(combination_engine, 'REPORT_HISTORICAL_PARITY_VERIFIED', True)
    args['bundle'].normalized_spec.strategy_v3_projection = None
    assert not engine.capability(args['bundle'], args['execution']).available


@pytest.mark.parametrize('change,code', [
    ({'tickSize': None}, 'TICK_SIZE'), ({'conId': 999}, 'IDENTITY'),
    ({'observedAt': '2026-10-16T20:00:00+00:00'}, 'NOT_CAUSAL'), ({'currency': 'CAD'}, 'IDENTITY')])
@pytest.mark.asyncio
async def test_instrument_evidence_is_required_and_causal_before_history_read(monkeypatch, change, code):
    engine, args, client = await fixture(monkeypatch)
    args['instrument_spec'].update(change)
    with pytest.raises(ReportInputsUnavailable, match=code):
        await engine.prepare_instance(**args)
    client.fetch_historical.assert_not_called()


@pytest.mark.parametrize('view', ['raw', 'qfq_split', 'adjusted_last'])
@pytest.mark.asyncio
async def test_explicit_price_view_is_rejected_without_provider_attestation(monkeypatch, view):
    engine, args, client = await fixture(monkeypatch)
    args['bundle'].normalized_spec.data_subscription_spec.subscriptions[0].metadata['adjustmentView'] = view
    capability = engine.capability(args['bundle'], args['execution'])
    assert not capability.available and capability.reason == 'REPORT_REQUIRED_PRICE_VIEW_UNPROVEN'
    client.fetch_historical.assert_not_called()


@pytest.mark.asyncio
async def test_original_multi_asset_or_fixed_universe_cannot_be_collapsed_by_symbol_override(monkeypatch):
    engine, args, _ = await fixture(monkeypatch)
    target = args['bundle'].normalized_spec.data_subscription_spec.subscriptions[0].model_copy(update={'symbol': 'SPY'})
    args['bundle'].normalized_spec.data_subscription_spec.subscriptions.append(target)
    assert not engine.capability(args['bundle'], args['execution']).available
    args['bundle'] = bundle()
    args['bundle'].manifest.universe_spec['allowedSymbols'] = ['QQQ']
    assert engine.capability(args['bundle'], args['execution']).reason == 'REPORT_FIXED_UNIVERSE_UNSUPPORTED'


@pytest.mark.asyncio
async def test_frozen_subcent_equity_tick_reaches_the_shared_engine_and_does_not_leak(monkeypatch):
    from ati_shared_sdk.common.historical_runtime.prices import execution_price_increment
    engine,args,_=await fixture(monkeypatch)
    args['instrument_spec']['tickSize']=.0001
    instance=await engine.prepare_instance(**args)
    result=await asyncio.to_thread(engine.run_prepared,instance,cancelled=threading.Event())
    assert result['complete'] and result['tradeCount']==1
    assert execution_price_increment('QQQ')==.01
