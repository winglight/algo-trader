"""Rejected answers may be repaired once, without weakening evidence checks."""
import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from src.copilot_service.chat import answer_chat, response_schema, validate_answer
from src.copilot_service.conditional_advice import conditional_entry_window, conditional_market
from src.copilot_service.conditional_candidates import nearby_candidates
from src.copilot_service.context import NativeContextClient
from src.copilot_service.repository import CopilotError


def snapshot():
    ref = 'market.price:' + 'a' * 64
    return dict(scope={'instrument': 'MNQ', 'timeframe': '5m'}, parts=[
        dict(id=ref, data={'price': '100.25'})], evidenceRefs=[ref],
        missingInputs=['MARKET_INDICATORS_TOO_LARGE'])


def run(outputs, *, context=None):
    calls = []
    async def complete(**kwargs):
        calls.append(kwargs)
        output = outputs[len(calls) - 1]
        if isinstance(output, Exception):
            raise output
        return deepcopy(output)
    async def execute():
        return await answer_chat(complete, request_id='user-request', user='Analyze the current chart.',
                                 messages=[], constraints={}, context=context if context is not None else snapshot())
    return execute, calls


def test_invalid_citation_is_repaired_against_exact_same_snapshot():
    context = snapshot()
    ref = context['evidenceRefs'][0]
    execute, calls = run([
        dict(answer='Unsupported answer', evidenceRefs=['market.price']),
        dict(answer='参考价 {{fact:price}}。指标证据不完整。', evidenceRefs=[ref],
             facts=[dict(id='price', label='参考价', operation='value',
                         sources=[dict(evidenceRef=ref, pointer='/price')])]),
    ], context=context)
    result = asyncio.run(execute())
    assert result['recommendation'] == 'HOLD' and result['tradePlans'] == []
    assert result['evidenceRefs'] == []
    assert result['missingInputs'] == context['missingInputs']
    assert result['executionAuthority'] is False
    assert [call['request_id'] for call in calls] == ['user-request', 'user-request:repair:1']
    prompts = [json.loads(call['prompt']) for call in calls]
    assert prompts[0]['evidenceSnapshot'] == prompts[1]['evidenceSnapshot'] == context
    assert prompts[1]['validationFeedback']['code'] == 'COPILOT_OUTPUT_EVIDENCE_INVALID'
    assert prompts[0]['outputSchema']['properties']['evidenceRefs']['items']['enum'] == [ref]
    assert calls[0]['response_schema'] == calls[1]['response_schema'] == prompts[0]['outputSchema']


@pytest.mark.parametrize('output,code', [
    (dict(answer='Bad reference', evidenceRefs=['invented']), 'COPILOT_OUTPUT_EVIDENCE_INVALID'),
    (dict(answer='Current price is 9999'), 'COPILOT_OUTPUT_NUMERIC_EVIDENCE_REQUIRED'),
    (dict(answer='{{fact:missing}}'), 'COPILOT_OUTPUT_FACT_INVALID'),
    (dict(answer=''), 'COPILOT_OUTPUT_INVALID'),
    (None, 'COPILOT_OUTPUT_INVALID'),
])
def test_repeated_invalid_outputs_are_rejected_after_one_repair(output, code):
    execute, calls = run([output, output])
    with pytest.raises(CopilotError) as error:
        asyncio.run(execute())
    assert error.value.code == code
    assert len(calls) == 2


@pytest.mark.parametrize('error', [httpx.ReadTimeout('unknown outcome'), CopilotError('COPILOT_AUTHORIZATION_CHANGED', 403)])
def test_unknown_transport_outcome_and_authorization_failure_are_never_retried(error):
    execute, calls = run([error])
    with pytest.raises(type(error)):
        asyncio.run(execute())
    assert len(calls) == 1


def test_valid_answer_and_explicit_missing_evidence_complete_once():
    execute, calls = run([dict(answer='No current evidence is available.', evidenceRefs=[], facts=[])],
                         context=dict(scope={}, parts=[], evidenceRefs=[], missingInputs=['NATIVE_CONTEXT_UNAVAILABLE']))
    result = asyncio.run(execute())
    assert result['missingInputs'] == ['NATIVE_CONTEXT_UNAVAILABLE']
    assert result['facts'] == result['evidenceRefs'] == []
    assert len(calls) == 1


def test_coverage_limits_are_retained_separately_from_missing_inputs():
    execute, calls = run([dict(answer='The available bars support this analysis.', missingInputs=[],
                              limitations=['Only the captured historical window is covered.'])])
    result = asyncio.run(execute())
    assert result['limitations'] == []  # Unclassified model prose is not trusted trade advice.
    assert result['missingInputs'] == ['MARKET_INDICATORS_TOO_LARGE']
    prompt = json.loads(calls[0]['prompt'])
    assert any('Chart analysis does not require strategy rules or account risk settings' in rule for rule in prompt['rules'])


def test_invalid_limitations_receive_bounded_validation_repair():
    execute, calls = run([dict(answer='Analysis', limitations='bad shape'), dict(answer='Analysis', limitations=[])])
    assert asyncio.run(execute())['limitations'] == []
    assert len(calls) == 2


def pending_breakout_snapshot():
    now = datetime(2026, 11, 23, 13, 42, tzinfo=timezone.utc)
    slot = now.replace(minute=40)
    prices = [(108, 98, 103), (130, 102, 115), (118, 105, 108), (115, 102, 106),
              (116, 110, 114), (114, 111, 113), (115, 112, 114), (114, 111.5, 113),
              (115, 110.5, 113), (115, 113, 114), (114.75, 112, 113.5)]
    bars = [dict(timestamp=(slot - timedelta(minutes=5*(len(prices) - i))).isoformat(),
                 high=high, low=low, close=close) for i, (high, low, close) in enumerate(prices)]
    parts = [
        dict(id='bars', kind='market.bars', source='market-data', nativePath='/market/historical',
             data=dict(symbol='MNQ', timeframe='5m', windowEnd=now.isoformat(), items=bars)),
        dict(id='quote', kind='market.price', source='market-data', nativePath='/market/price/latest',
             data=dict(symbol='MNQ', price=114, price_source='last', timestamp=now.isoformat())),
        dict(id='live', kind='market.current_bar', source='market-data', nativePath='/market/bar/latest',
             data=dict(symbol='MNQ', timeframe='5m', timestamp=slot.isoformat(),
                       open=113.5, high=115, low=112, close=113.75, volume=417, is_closed=False)),
    ]
    return now, dict(scope=dict(domain='chart', instrument='MNQ', timeframe='5m'), capturedAt=now.isoformat(),
                     parts=parts, evidenceRefs=[part['id'] for part in parts], missingInputs=[])


@pytest.mark.parametrize('endorsed', [True, False])
def test_qualified_plan_is_reviewed_before_breakout_after_a_generic_hold(monkeypatch, endorsed):
    now, context = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    prompts = []

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        prompts.append(prompt)
        candidate, = prompt['nearbyConditionalCandidates']
        assert candidate['distanceFromTrade'] == '2'
        assert float(prompt['conditionalDistanceLimit']) >= 2
        if 'validationFeedback' not in prompt or not endorsed:
            return dict(answer='Wait for a confirmed breakout.', recommendation='HOLD')
        return dict(answer='Pending breakout.', recommendation='CONDITIONAL',
                    tradePlans=[candidate['proposal']], facts=candidate['facts'])

    result = asyncio.run(answer_chat(complete, request_id='pending', user='Give a nearby conditional trade plan.',
                                     messages=[], constraints={}, context=context))
    assert len(prompts) == 2 and prompts[0]['evidenceSnapshot'] == prompts[1]['evidenceSnapshot']
    if not endorsed:
        assert result['recommendation'] == 'HOLD' and result['tradePlans'] == []
        assert result['adviceReason'] == 'COPILOT_ADVICE_CANDIDATE_NOT_CONFIRMED'
        return
    assert result['recommendation'] == 'CONDITIONAL' and result['executionAuthority'] is False
    plan, = result['tradePlans']
    assert (plan['entryPrice'], plan['stopLossPrice'], plan['takeProfitPrices']) == ('116', '110.5', ['130'])
    assert plan['entryPriceBoundary'] == '117'
    assert plan['adviceValidUntil'] > now.timestamp()
    assert 'Review the plan now' in result['answer'] and 'Volume so far 417.00' in result['answer']
    assert '1 point beyond the trigger' in result['answer']


def test_conditional_entry_needs_tick_room_beyond_trigger_at_the_reward_risk_floor():
    from ati_shared_sdk.common.copilot.trade_plans import conditional_entry_boundary

    assert conditional_entry_boundary('sell', '25805.50', '25818.75', ['25778.5', '25765'],
                                      '.25', Decimal('1.5')) == Decimal('25802.75')
    assert conditional_entry_boundary('sell', '26369.25', '26416.5', ['26321.5'],
                                      '.25', Decimal('1.5')) is None
    assert conditional_entry_boundary('buy', '100', '98', ['103'], '.25', Decimal('1.5')) is None


@pytest.mark.parametrize('side,stop,target,narrow_target,farther_target,limit', [
    ('buy', '98', '105.5', '105.25', '106', '101'),
    ('sell', '102', '94.5', '94.75', '94', '99'),
])
def test_entry_window_uses_nearest_target_and_accepts_exactly_four_ticks(side, stop, target, narrow_target, farther_target, limit):
    threshold = Decimal('1.5')
    window = conditional_entry_window(side, '100', stop, [target, farther_target], '.25', threshold)
    assert window.qualifies and window.boundary == Decimal(limit) and window.available == window.required == Decimal('1')
    narrow = conditional_entry_window(side, '100', stop, [narrow_target, farther_target], '.25', threshold)
    assert not narrow.qualifies and narrow.available == Decimal('.75')


def test_model_proposal_cannot_bypass_minimum_entry_room():
    now, context = pending_breakout_snapshot()
    ratio = Decimal('1.5')
    candidate, = nearby_candidates(context, conditional_market(context)[0], minimum_reward_risk=ratio)
    context['parts'][0]['data']['items'][1]['high'] = 125
    rejected = {}
    assert not nearby_candidates(context, conditional_market(context)[0], rejected=rejected, minimum_reward_risk=ratio)
    assert rejected['buy']['COPILOT_ADVICE_NO_ENTRY_ROOM']['available'] == Decimal('.25')
    proposed = dict(answer='Await the close.', recommendation='CONDITIONAL',
                    facts=candidate['facts'], tradePlans=[candidate['proposal']])
    result = validate_answer(proposed, context, user='Give a nearby conditional trade plan.', now=now, minimum_reward_risk=ratio)
    assert result['adviceReason'] == 'COPILOT_ADVICE_NO_ENTRY_ROOM'
    assert result['tradePlans'] == []
    assert 'at most 0.25 points' in result['answer']


def test_shortlist_uses_actual_trade_distance_and_the_forming_bar_range():
    _, context = pending_breakout_snapshot()
    too_far = deepcopy(context)
    too_far['parts'][1]['data']['price'] = 102
    assert nearby_candidates(too_far, conditional_market(too_far)[0]) == []
    touched_stop = deepcopy(context)
    touched_stop['parts'][2]['data']['low'] = 109
    assert nearby_candidates(touched_stop, conditional_market(touched_stop)[0]) == []


@pytest.mark.parametrize('question, expected', [
    ('Give a nearby conditional trade plan.', (
        'The forming bar low (opened 2026-11-23 13:40 UTC) was 62.00, below the stop threshold of 94.00.',
        'The completed bar high (opened 2026-11-23 13:35 UTC) was 158.00, above the stop threshold of 154.00.',
        'Earlier swings provide no target strictly below 94.00.',
        '84.00 points (2 × the median true range of the last 6 completed bars)', 'at least 2.25:1',
    )),
    ('请给出一个条件交易计划。', (
        '形成中 K 线低点（2026-11-23 13:40 UTC 开盘）为 62.00，低于止损阈值 94.00。',
        '完结 K 线高点（2026-11-23 13:35 UTC 开盘）为 158.00，高于止损阈值 154.00。',
        '此前的摆动点没有提供严格低于 94.00 的目标。', '最多 84.00 点', '至少 2.25:1',
    )),
])
def test_hold_explains_each_side_with_source_and_active_thresholds(monkeypatch, question, expected):
    now, context = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    historical, quote, live = (part['data'] for part in context['parts'])
    prices = [(199, 131, 137), (184, 123, 162), (164, 134, 148), (155, 104, 115), (139, 100, 116),
              (164, 94, 141), (150, 111, 147), (154, 109, 127), (145, 108, 136), (158, 102, 110)]
    historical['items'] = [dict(row, high=high, low=low, close=close)
                          for row, (high, low, close) in zip(historical['items'][-len(prices):], prices)]
    quote['price'] = 85
    live.update(open=110, high=140, low=62, close=90)

    async def complete(**kwargs):
        assert 'nearbyConditionalCandidates' not in json.loads(kwargs['prompt'])
        return dict(answer='Model supplied no specific explanation.', recommendation='HOLD')

    result = asyncio.run(answer_chat(complete, request_id='screen', user=question, messages=[], constraints={},
                                     context=context, minimum_reward_risk=Decimal('2.25')))
    assert result['adviceReason'] == 'COPILOT_ADVICE_INVALIDATED_STRUCTURE'
    assert result['tradePlans'] == result['contingencyPlans'] == [] and result['executionAuthority'] is False
    assert all(fragment in result['answer'] for fragment in expected)


def test_hold_distinguishes_a_touched_target_from_a_broken_stop(monkeypatch):
    now, context = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    context['parts'][1]['data']['price'] = 116
    context['parts'][2]['data']['high'] = 130

    async def complete(**kwargs):
        return dict(answer='Wait.', recommendation='HOLD')

    result = asyncio.run(answer_chat(complete, request_id='target-touch', user='Give a nearby conditional trade plan.',
                                     messages=[], constraints={}, context=context))
    assert result['tradePlans'] == []
    assert '130.00, equal to the target threshold of 130.00' in result['answer']


@pytest.mark.parametrize('cache, broker, recommendation', [
    ('fresh', 'unused', 'CONDITIONAL'),
    ('stale', 'verified', 'CONDITIONAL'),
    ('gap', 'verified', 'CONDITIONAL'),
    ('stale', 'incomplete', 'HOLD'),
    ('stale', 'timeout', 'HOLD'),
])
def test_plan_request_recovers_recent_closed_bars_from_broker(monkeypatch, cache, broker, recommendation):
    now, fixture = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    primary, quote, live = [part['data'] for part in fixture['parts']]
    history = [dict(row, is_closed=True, end=(datetime.fromisoformat(row['timestamp']) + timedelta(minutes=5)).isoformat())
               for row in primary['items']]
    cached = history if cache == 'fresh' else history[:-6] if cache == 'stale' else history[:-4] + history[-3:]
    verifying = []
    paths = []

    def native(request):
        path, params = request.url.path, request.url.params
        paths.append(path)
        if path == '/market/price/latest':
            return httpx.Response(200, json=quote)
        if path == '/market/historical' and params['timeframe'] == '5m':
            assert params['schedule_backfill'] == 'false'
            return httpx.Response(200, json=dict(symbol='MNQ', timeframe='bar_5m', items=[*cached, live]))
        if path == '/market/historical/verified':
            verifying.append(dict(params))
            if broker == 'timeout':
                raise httpx.ReadTimeout('broker history timed out', request=request)
            return httpx.Response(200, json=dict(symbol='MNQ', timeframe='bar_5m',
                items=history[:-1] if broker == 'incomplete' else history,
                sourceCoverage=dict(complete=True, symbol='MNQ', timeframe='bar_5m',
                                    start=params['start'], end=params['end'])))
        return httpx.Response(503)

    async def resolve():
        return 'http://core'

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        if recommendation == 'HOLD':
            assert 'nearbyConditionalCandidates' not in prompt
            return dict(answer='No plan available.', recommendation='HOLD')
        candidate, = prompt['nearbyConditionalCandidates']
        return dict(answer='Pending breakout.', recommendation='CONDITIONAL',
                    tradePlans=[candidate['proposal']], facts=candidate['facts'])

    async def run_request():
        user = 'Give a nearby conditional trade plan.'
        client = NativeContextClient(resolve, 'fixture-secret', transport=httpx.MockTransport(native), clock=lambda: now)
        context = await client.capture(dict(domain='chart', instrument='MNQ', timeframe='5m'),
                                       username='reader', roles=[], question=user)
        return await answer_chat(complete, request_id='recover-chart', user=user, messages=[],
                                 constraints={}, context=context), context

    result, context = asyncio.run(run_request())
    assert '/market/news/historical' not in paths
    assert result['recommendation'] == recommendation and result['executionAuthority'] is False
    if cache == 'fresh':
        assert not verifying
    else:
        boundary = now.replace(minute=40)
        assert verifying == [dict(symbol='MNQ', timeframe='5m', start=(boundary - timedelta(hours=2)).isoformat(),
                                  end=boundary.isoformat())]
    bars = next(part for part in context['parts'] if part['kind'] == 'market.bars')
    assert bars['nativePath'] == ('/market/historical/verified' if broker == 'verified' else '/market/historical')
    assert 'Volume so far 417.00' in result['answer']
    if recommendation == 'HOLD':
        assert result['tradePlans'] == []
        assert 'MARKET_RECENT_CLOSED_BARS_UNAVAILABLE' in result['missingInputs']
        assert 'Neither the market cache nor the broker history supplied' in result['answer']
    else:
        assert result['tradePlans'][0]['entryPrice'] == '116'
        assert bars['id'] in result['evidenceRefs']


@pytest.mark.parametrize('next_close_available', [True, False])
def test_plan_capture_recovers_once_when_history_cutoff_crosses_a_five_minute_close(monkeypatch, next_close_available):
    _, fixture = pending_breakout_snapshot()
    boundary = datetime(2026, 11, 25, 14, 5, tzinfo=timezone.utc)
    before = boundary - timedelta(microseconds=159532)
    after = boundary + timedelta(microseconds=498444)
    current_time = before
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: after))
    original_rows = fixture['parts'][0]['data']['items']
    rows = [dict(row, timestamp=(boundary - timedelta(minutes=5 * (len(original_rows) + 1 - index))).isoformat())
            for index, row in enumerate(original_rows)]
    newest = dict(timestamp=(boundary - timedelta(minutes=5)).isoformat(), end=boundary.isoformat(),
                  is_closed=True, low=112, high=115, close=114)
    cutoffs, trade_times, verified_cutoffs, prompts = [], [], [], []

    def native(request):
        nonlocal current_time
        path, params = request.url.path, request.url.params
        if path == '/market/price/latest':
            traded_at = boundary - timedelta(microseconds=112843) if not trade_times else after
            trade_times.append(traded_at)
            return httpx.Response(200, json=dict(price=114, price_source='last', timestamp=traded_at.isoformat()))
        if path == '/market/historical' and params['timeframe'] == '5m':
            cutoff = datetime.fromisoformat(params['end'])
            cutoffs.append(cutoff)
            current_time = after
            items = [*rows, newest] if cutoff >= boundary and next_close_available else rows
            return httpx.Response(200, json=dict(symbol='MNQ', timeframe='5m', items=items))
        if path == '/market/historical/verified':
            verified_cutoffs.append(datetime.fromisoformat(params['end']))
        return httpx.Response(404)

    async def resolve():
        return 'http://core'

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        prompts.append(prompt)
        if not next_close_available:
            assert 'nearbyConditionalCandidates' not in prompt
            return dict(answer='Wait.', recommendation='HOLD')
        candidate, = prompt['nearbyConditionalCandidates']
        return dict(answer='Pending breakout.', recommendation='CONDITIONAL',
                    tradePlans=[candidate['proposal']], facts=candidate['facts'])

    async def run_request():
        user = 'Give a nearby conditional trade plan.'
        client = NativeContextClient(resolve, 'fixture-secret', transport=httpx.MockTransport(native),
                                     clock=lambda: current_time)
        context = await client.capture(fixture['scope'], username='reader', roles=[], question=user)
        assert len(prompts) == 0
        return await answer_chat(complete, request_id='boundary', user=user, messages=[], constraints={}, context=context)

    result = asyncio.run(run_request())
    assert cutoffs == [before, after] and len(trade_times) == 2 and len(prompts) == 1
    assert verified_cutoffs == ([] if next_close_available else [boundary])
    evidence = {part['kind']: part['data'] for part in prompts[0]['evidenceSnapshot']['parts']}
    assert evidence['market.price']['timestamp'] == after.isoformat()
    assert 'MARKET_CURRENT_BAR_UNAVAILABLE' in result['missingInputs']
    if next_close_available:
        assert evidence['market.bars']['items'][-1] == newest
        assert result['recommendation'] == 'CONDITIONAL' and len(result['tradePlans']) == 1
    else:
        assert result['adviceReason'] == 'COPILOT_ADVICE_CLOSED_BARS_UNAVAILABLE'
        assert not result['tradePlans']


@pytest.mark.parametrize('forming_available', [True, False])
def test_latest_closed_edge_can_be_monitored_without_an_extra_bar(monkeypatch, forming_available):
    now, context = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    context['parts'][0]['data']['items'][1]['high'] = 133
    context['parts'][0]['data']['items'][-1].update(high=117, close=116.25)
    context['parts'][1]['data']['price'] = 116.5
    if forming_available:
        context['parts'][2]['data'].update(open=116.25, high=116.75, low=114.25, close=116.5)
    else:
        context['parts'].pop()
        context['evidenceRefs'].remove('live')
        context['missingInputs'] = ['MARKET_CURRENT_BAR_UNAVAILABLE']

    async def complete(**kwargs):
        candidate, = json.loads(kwargs['prompt'])['nearbyConditionalCandidates']
        return dict(answer='Pending breakout.', recommendation='CONDITIONAL',
                    tradePlans=[candidate['proposal']], facts=candidate['facts'])

    result = asyncio.run(answer_chat(complete, request_id='closed-edge', user='Give a nearby conditional trade plan.',
                                     messages=[], constraints={}, context=context))
    assert result['recommendation'] == 'CONDITIONAL'
    plan, = result['tradePlans']
    assert (plan['entryPrice'], plan['stopLossPrice'], plan['takeProfitPrices']) == ('117', '110.5', ['133'])
    assert plan['entryPriceBoundary'] == '118'
    assert result['executionAuthority'] is False


@pytest.mark.parametrize('minimum_reward_risk, recommendation, reason', [
    ('2', 'HOLD', 'COPILOT_OUTPUT_PLAN_QUALITY'),
    ('1.4', 'HOLD', 'COPILOT_ADVICE_NO_ENTRY_ROOM'),
    ('1.39', 'CONDITIONAL', None),
])
def test_mnq_pullback_uses_saved_reward_risk_for_shortlist_and_validation(monkeypatch, minimum_reward_risk, recommendation, reason):
    _, context = pending_breakout_snapshot()
    now = datetime(2026, 11, 24, 1, 27, 20, tzinfo=timezone.utc)
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: now))
    prices = [
        (26858.5, 26799.5, 26845.25), (26863.75, 26794.5, 26796.5),
        (26828.25, 26775, 26814.75), (26847.75, 26809.5, 26836.75),
        (26837.5, 26813.75, 26829.25), (26835.75, 26807.25, 26833.25),
        (26880.75, 26827.75, 26874), (26930.25, 26866.75, 26901.5),
        (27020, 26892.5, 27013.75), (27035.75, 26958, 26990.25),
        (27003.25, 26942.25, 26946), (26979.25, 26941.25, 26952),
    ]
    context['capturedAt'] = now.isoformat()
    slot = now.replace(minute=25, second=0)
    context['parts'][0]['data'].update(windowEnd=now.isoformat(), items=[
        dict(timestamp=(slot - timedelta(minutes=5 * (len(prices) - index))).isoformat(),
             high=high, low=low, close=close)
        for index, (high, low, close) in enumerate(prices)
    ])
    context['parts'][1]['data'].update(price=26959.25, timestamp='2026-11-24T01:27:19.589846Z')
    context['parts'].pop()
    context['evidenceRefs'].remove('live')
    context['missingInputs'] = ['MARKET_CURRENT_BAR_UNAVAILABLE']

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        assert any(f'at least {minimum_reward_risk}:1 gross reward/risk' in rule for rule in prompt['rules'])
        if recommendation == 'CONDITIONAL':
            candidate, = prompt['nearbyConditionalCandidates']
            return dict(answer='Pending breakout.', recommendation='CONDITIONAL',
                        tradePlans=[candidate['proposal']], facts=candidate['facts'])
        assert 'nearbyConditionalCandidates' not in prompt
        return dict(answer='No plan available.', recommendation='HOLD')

    result = asyncio.run(answer_chat(complete, request_id='mnq-pullback', user='Give a nearby conditional trade plan.',
                                     messages=[], constraints={}, context=context,
                                     minimum_reward_risk=Decimal(minimum_reward_risk)))
    assert result['recommendation'] == recommendation
    if recommendation == 'CONDITIONAL':
        plan, = result['tradePlans']
        assert plan['side'] == 'sell'
        assert result['executionAuthority'] is False
        return
    assert result['adviceReason'] == reason
    assert result['tradePlans'] == []
    if reason == 'COPILOT_OUTPUT_PLAN_QUALITY':
        assert '134.00 points of potential reward for 94.50 points of structural risk' in result['answer']
        assert '1.42:1' in result['answer']
    else:
        assert 'at most 0.5 points' in result['answer']
    assert 'The forming bar is unavailable.' in result['answer']


def test_expired_market_snapshot_is_reported_instead_of_generic_hold(monkeypatch):
    now, context = pending_breakout_snapshot()
    monkeypatch.setattr('src.copilot_service.chat.datetime',
                        SimpleNamespace(now=lambda _: now + timedelta(seconds=31)))

    async def complete(**kwargs):
        assert kwargs['request_id'] == 'expired'
        return dict(answer='Wait.', recommendation='HOLD')

    result = asyncio.run(answer_chat(complete, request_id='expired', user='Give a nearby conditional trade plan.',
                                     messages=[], constraints={}, context=context))
    assert result['adviceReason'] == 'COPILOT_ADVICE_SNAPSHOT_EXPIRED'
    assert result['tradePlans'] == []


@pytest.mark.parametrize('state', ['approved', 'changed_terms', 'invalidated', 'unconfirmed', 'stale_trade', 'timed_out'])
def test_worker_rechecks_slow_chart_reply_once_and_persists_the_answer_evidence(monkeypatch, state):
    from unittest.mock import AsyncMock
    from src.copilot_service.service import CopilotService

    now, original = pending_breakout_snapshot()
    original['contextHash'] = 'original'
    at = now + timedelta(seconds=35)
    monkeypatch.setattr('src.copilot_service.chat.datetime', SimpleNamespace(now=lambda _: at))
    fresh = deepcopy(original)
    fresh.update(contextHash='refreshed', capturedAt=at.isoformat())
    for part in fresh['parts']:
        part['id'] += '-refreshed'
    fresh['evidenceRefs'] = [part['id'] for part in fresh['parts']]
    fresh['parts'][0]['data']['windowEnd'] = at.isoformat()
    if state != 'stale_trade':
        fresh['parts'][1]['data'].update(price=114.25, timestamp=at.isoformat())
    if state == 'invalidated':
        fresh['parts'][2]['data'].update(low=109)
    if state == 'changed_terms':
        fresh['parts'][0]['data']['items'][1]['high'] = 131
    repository = SimpleNamespace(session=AsyncMock(return_value=dict(scope_json=json.dumps(original['scope']))),
                                 history=AsyncMock(return_value=[]), save_context=AsyncMock(),
                                 finish=AsyncMock(return_value=True))
    read = AsyncMock(side_effect=[original, TimeoutError() if state == 'timed_out' else fresh])

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        assert prompt['evidenceSnapshot'] == original
        candidate, = prompt['nearbyConditionalCandidates']
        if state == 'unconfirmed':
            return dict(answer='Wait.', recommendation='HOLD')
        return dict(answer='Pending setup.', recommendation='CONDITIONAL',
                    facts=candidate['facts'], tradePlans=[candidate['proposal']])

    model = AsyncMock(side_effect=complete)
    authority = SimpleNamespace(authorize=AsyncMock(return_value=dict(owner='owner', revision='current')))
    service = CopilotService(repository, SimpleNamespace(complete=model), authority, context=SimpleNamespace(capture=read))
    turn = dict(id='turn', session_id='session', request_id='slow', input=dict(
        _principal='user', _authorizationRevision='current', _productBinding={}, feature='chat',
        text='Give a nearby conditional trade plan.'))
    asyncio.run(service._execute(turn, 'worker'))

    result = repository.finish.await_args.kwargs['result']
    model.assert_awaited_once()
    assert read.await_count == 2 and authority.authorize.await_count == 3
    evidence = original if state == 'timed_out' else fresh
    repository.save_context.assert_awaited_once_with('turn', 'worker', evidence)
    assert result['contextHash'] == evidence['contextHash'] and result['contextId'] == 'turn'
    assert set(result['evidenceRefs']) <= set(evidence['evidenceRefs'])
    if state == 'approved':
        plan, = result['tradePlans']
        assert (plan['entryPrice'], plan['stopLossPrice'], plan['takeProfitPrices']) == ('116', '110.5', ['130'])
        assert result['recommendation'] == 'CONDITIONAL' and result['executionAuthority'] is False
        assert 'Latest trade at capture 114.25' in result['answer']
        return
    assert result['tradePlans'] == [] and result['recommendation'] == 'HOLD'
    assert result['adviceReason'] == {
        'changed_terms': 'COPILOT_ADVICE_MARKET_CHANGED',
        'invalidated': 'COPILOT_ADVICE_INVALIDATED_STRUCTURE',
        'unconfirmed': 'COPILOT_ADVICE_CANDIDATE_NOT_CONFIRMED',
        'stale_trade': 'COPILOT_ADVICE_FRESH_TRADE_UNAVAILABLE',
        'timed_out': 'COPILOT_ADVICE_SNAPSHOT_EXPIRED',
    }[state]
    if state == 'stale_trade':
        assert 'A fresh actual trade price for the instrument could not be verified.' in result['answer']


@pytest.mark.parametrize('second_is_valid', [True, False])
def test_intraday_why_question_reports_verified_jump_and_preserves_causal_answer(second_is_valid):
    _, context = pending_breakout_snapshot()
    now = datetime(2026, 11, 23, 14, 7, tzinfo=timezone.utc)
    slot = now.replace(minute=5)
    context['capturedAt'] = now.isoformat()
    data = context['parts'][0]['data']
    data['windowEnd'] = now.isoformat()
    closes = (25950.75, 25930, 25896.25, 25871.75, 26681.75, 26859.5)
    data['items'] = [dict(timestamp=(slot-timedelta(minutes=5*(len(closes)-i))).isoformat(),
                          low=price-5, high=price+5, close=price) for i, price in enumerate(closes)]
    context['parts'][1]['data'].update(price=26860, timestamp=now.isoformat())
    context['parts'].pop()
    context['evidenceRefs'].remove('live')
    article_url = 'https://news.google.com/rss/articles/fixture-catalyst'
    context['parts'].append(dict(id='news', kind='market.external_news', data=dict(items=[
        dict(citation='news_a', title='NVIDIA announces the return of its CEO', publisher='NVIDIA', url=article_url,
             published_time=(now-timedelta(minutes=1)).isoformat()),
    ])))
    context['evidenceRefs'].append('news')
    prompts = []

    async def complete(**kwargs):
        prompt = json.loads(kwargs['prompt'])
        prompts.append(prompt)
        assert prompt['outputSchema']['properties']['recommendation']['enum'] == ['OBSERVATION']
        assert prompt['outputSchema']['properties']['tradePlans']['maxItems'] == 0
        assert 'verifiedRecentMove' in prompt
        assert 'nearbyConditionalCandidates' not in prompt
        if len(prompts) == 2 and second_is_valid:
            return dict(recommendation='OBSERVATION', answer='英伟达公告称黄仁勋复任，这是这段拉升的可能催化。 {{source:news_a}}',
                        evidenceRefs=['news'])
        return dict(recommendation='HOLD', answer='等待下一根完结 K 线。')

    result = asyncio.run(answer_chat(complete, request_id='jump', user='发生了什么？ 为什么忽然大涨了800点？',
                                     messages=[], constraints={}, context=context))
    assert [prompt['evidenceSnapshot'] for prompt in prompts] == [context, context]
    assert result['recommendation'] == 'OBSERVATION' and result['tradePlans'] == []
    assert '从 25871.75 到 26681.75，变动 810.00 点' in result['answer']
    assert '2026-11-23T13:55:00+00:00' in result['answer']
    if second_is_valid:
        assert result['answer'].startswith('英伟达公告称黄仁勋复任') and f'[NVIDIA](<{article_url}>)' in result['answer']
    else:
        assert '证据不足以确认这次行情变化的原因' in result['answer']
    assert 'HOLD' not in result['answer'] and '等待下一根' not in result['answer']


def test_cause_only_is_observational_and_mixed_trade_request_keeps_trade_contract():
    _, context = pending_breakout_snapshot()
    for question in ('What just happened?', 'Why did MNQ spike?', '为什么突然跳水？'):
        assert response_schema(context, user=question)['properties']['recommendation']['enum'] == ['OBSERVATION']
    for question in ('Why did MNQ spike and should I buy?', '为什么大涨？现在要不要做多？'):
        assert 'CONDITIONAL' in response_schema(context, user=question)['properties']['recommendation']['enum']


@pytest.mark.parametrize('valid_repair', [True, False])
def test_mnq_today_explains_attribution_gap_and_keeps_headlines_from_frozen_evidence(valid_repair, caplog):
    question = '为什么MNQ今天大幅下跌了近2个点？'
    now = '2026-12-04T10:26:54+00:00'
    price_ref = 'market.price:' + 'a' * 64
    news_ref = 'market.external_news:' + 'b' * 64
    url = 'https://news.google.com/rss/articles/mnq-screenshot-regression'
    published = '2026-12-04T04:21:25+00:00'
    headline = 'Nasdaq futures slide 2.6% on AI funding concerns'
    context = dict(scope=dict(domain='chart', instrument='MNQ', timeframe='1d'), capturedAt=now,
                   missingInputs=['MARKET_CURRENT_BAR_UNAVAILABLE'], evidenceRefs=[price_ref, news_ref],
                   parts=[
                       dict(id=price_ref, kind='market.price', source='market-data', nativePath='/market/price/latest',
                            data=dict(symbol='MNQ', price='27149', timestamp=now, price_source='last')),
                       dict(id=news_ref, kind='market.external_news', data=dict(items=[
                           dict(citation='news_a', title=headline, publisher='Market Desk', url=url, published_time=published),
                           dict(citation='news_b', title='Unsafe link', publisher='Unknown', url='https://other.example/item'),
                       ])),
                   ])
    initial = dict(recommendation='OBSERVATION', answer='报道称期货下滑，报道时间是 04:21:25。 {{source:news_a}}',
                   evidenceRefs=[news_ref])
    if valid_repair:
        repair = dict(recommendation='OBSERVATION',
                      answer='报道于 {{fact:published}} 发布，提到 AI 融资担忧。缺少同一合约的异动时间，无法确认因果。 {{source:news_a}}',
                      evidenceRefs=[news_ref], facts=[
                          dict(id='published', label='报道时间', operation='value',
                               sources=[dict(evidenceRef=news_ref, pointer='/items/0/published_time')]),
                      ])
    else:
        repair = dict(recommendation='OBSERVATION',
                      answer='2026-12-04 04:21 的报道提到融资担忧。 {{source:news_a}}', evidenceRefs=[news_ref])
    outputs = iter((initial, repair))
    calls = []

    async def complete(**kwargs):
        calls.append(json.loads(kwargs['prompt']))
        return next(outputs)

    result = asyncio.run(answer_chat(complete, request_id='mnq-original', user=question, messages=[],
                                     constraints={}, context=context))
    assert len(calls) == 2
    assert all(prompt['user'] == question and prompt['evidenceSnapshot'] == context for prompt in calls)
    assert calls[1]['validationFeedback']['code'] == 'COPILOT_OUTPUT_NUMERIC_EVIDENCE_REQUIRED'
    assert 'clock time' in calls[1]['validationFeedback']['instruction']
    assert calls[0]['outputSchema']['properties']['recommendation']['enum'] == ['OBSERVATION']
    assert result['recommendation'] == 'OBSERVATION' and result['tradePlans'] == []
    assert result['executionAuthority'] is False
    assert result['evidenceRefs'] == [news_ref, price_ref]
    assert f'[{headline} · Market Desk](<{url}>) · 2026-12-03 23:21:25 EST' in result['answer']
    assert 'Unsafe link' not in result['answer']
    assert '27149.00' in result['answer']
    assert 'attempt=1 code=COPILOT_OUTPUT_NUMERIC_EVIDENCE_REQUIRED' in caplog.text
    if valid_repair:
        assert published in result['answer'] and '缺少同一合约的异动时间' in result['answer']
        assert 'attempt=2' not in caplog.text
    else:
        assert '同一合约的变动时段' in result['answer'] and '交叉核实' in result['answer']
        assert 'attempt=2 code=COPILOT_OUTPUT_NUMERIC_EVIDENCE_REQUIRED' in caplog.text
        assert '2026-12-04 04:21' not in result['answer']


def test_market_brief_renders_only_frozen_news_links_without_treating_urls_as_numbers():
    context=snapshot()
    news_ref='market.external_news:'+('b'*64)
    window_ref='market.research_window:'+('c'*64)
    url='https://news.google.com/rss/articles/fixture123?key=456'
    context['capturedAt']='2026-11-23T14:40:00Z'
    context['evidenceRefs'].extend([news_ref,window_ref])
    context['parts'].extend([
        dict(id=window_ref,kind='market.research_window',source='analysis-request',
             data={'date':'2026-11-19','end_time':'2026-11-20T05:00:00Z'}),
        dict(id=news_ref,kind='market.external_news',data={'items':[
            dict(citation='news_a',publisher='Market 24',url=url),
        ]}),
    ])
    execute,calls=run([dict(answer='Unverified report {{source:news_z}}.'),
                       dict(answer='Reported event. {{source:news_a}}')],context=context)
    result=asyncio.run(execute())
    assert result['recommendation'] == 'OBSERVATION'
    assert result['answer']==f'Reported event. [Market 24](<{url}>)'
    assert result['evidenceRefs']==[news_ref]
    first,second=(json.loads(call['prompt']) for call in calls)
    assert first['evidenceSnapshot']==second['evidenceSnapshot']==context
    assert first['marketAnalysisRules']==second['marketAnalysisRules']
    assert second['validationFeedback']['code']=='COPILOT_OUTPUT_EVIDENCE_INVALID'


@pytest.mark.parametrize('revoke', [False, True])
def test_worker_captures_once_and_rechecks_binding_before_repair(revoke):
    from types import SimpleNamespace
    from src.copilot_service.service import CopilotService
    captures, writes, calls, checks = [], [], [], []
    context = dict(snapshot(), contextHash='frozen-hash')
    async def authorize(*args, **kwargs):
        checks.append(kwargs)
        return dict(owner='owner', revision='changed' if revoke and len(checks) == 3 else 'original')
    async def session(*args):
        return dict(scope_json=json.dumps(context['scope']))
    async def capture(*args, **kwargs):
        captures.append(args)
        return context
    async def save_context(*args):
        assert args[-1] == context
    async def history(*args, **kwargs):
        return []
    async def finish(*args, **kwargs):
        writes.append(kwargs['result'])
    async def complete(**kwargs):
        calls.append(kwargs)
        return dict(answer='Unsupported reference', evidenceRefs=['invented']) if len(calls) == 1 else dict(answer='Coverage is incomplete.')
    service = CopilotService(SimpleNamespace(session=session, save_context=save_context, history=history, finish=finish),
        SimpleNamespace(complete=complete), SimpleNamespace(authorize=authorize), context=SimpleNamespace(capture=capture))
    turn = dict(id='turn', session_id='session', request_id='user-request', input=dict(
        _principal='user', _authorizationRevision='original', _productBinding={'bindingGeneration': 'current'}, _minimumRewardRisk='1.4',
        feature='chat', text='Analyze the chart.'))
    if revoke:
        with pytest.raises(CopilotError, match='COPILOT_AUTHORIZATION_CHANGED'):
            asyncio.run(service._execute(turn, 'worker'))
        assert len(calls) == 1 and not writes
    else:
        asyncio.run(service._execute(turn, 'worker'))
        assert len(calls) == 2
        assert all(call['expected_binding'] == turn['input']['_productBinding'] for call in calls)
        assert writes[0]['contextHash'] == 'frozen-hash' and writes[0]['contextId'] == 'turn'
    assert len(captures) == 1
    assert all('at least 1.4:1 gross reward/risk' in call['prompt'] for call in calls)
