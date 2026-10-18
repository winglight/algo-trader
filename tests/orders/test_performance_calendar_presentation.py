"""Calendar counts distinguish completed rounds from matched detail segments."""
import asyncio
import json
from copy import deepcopy
from datetime import date

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.performance_calendar import build_calendar, calendar_snapshot, unavailable_calendar


def fill(identifier, side, effect, *, quantity=1, links=()):
    return {
        'adapter_execution_id': f'execution-{identifier}', 'order_id': str(identifier),
        'adapter_id': 'test', 'account': 'TEST', 'contract_fingerprint': 'conid:1',
        'symbol': 'TEST', 'sec_type': 'STK', 'fill_time': f'2026-10-15T14:{identifier:02}:00Z',
        'quantity': quantity, 'price': 100 + identifier, 'commission': 0,
        'currency': 'USD', 'commission_currency': 'USD', 'price_multiplier': 1,
        'side': side, 'position_effect': effect, 'metrics_owner_id': 'test-owner',
        'entry_order_links': [{'order_id': str(order), 'quantity': qty} for order, qty in links],
    }


def render(rows):
    ledger = PerformanceLedger(rows)
    snapshot = ledger.snapshot(reporting_policy='paper_matched_only')
    before = deepcopy(snapshot)
    result = build_calendar(
        snapshot, month_anchor=date(2026, 10, 1), rounds_by_id=ledger.rounds,
    )
    assert snapshot == before, 'Presentation must not mutate accounting'
    return result, snapshot


def test_mixed_directions_three_rounds_four_segments_preserve_money_and_counts():
    result, snapshot = render([
        fill(1, 'SELL', 'OPEN'), fill(2, 'BUY', 'CLOSE', links=[(1, 1)]),
        fill(3, 'BUY', 'OPEN', quantity=2),
        fill(4, 'SELL', 'CLOSE', links=[(3, 1)]),
        fill(5, 'SELL', 'CLOSE', links=[(3, 1)]),
        fill(6, 'SELL', 'OPEN'), fill(7, 'BUY', 'CLOSE', links=[(6, 1)]),
    ])
    day = result['days'][0]
    group = day['groups'][0]
    assert group['side'] == 'Mixed'
    assert group['tradeTimes'] == day['tradeCount'] == result['stats']['totalTrades'] == 3
    assert result['month_summary']['tradeCount'] == 3
    assert group['matchedSegmentCount'] == day['matchedSegmentCount'] == 4
    assert result['stats']['matchedSegmentCount'] == result['month_summary']['matchedSegmentCount'] == 4
    assert len(result['trades']) == 4
    assert {t['PositionSide'] for t in result['trades']} == {'Long', 'Short'}
    assert sum(t['FifoPnlRealized'] for t in result['trades']) == group['netPnl'] == day['netPnl']
    assert result['stats']['netPnl'] == float(snapshot['metrics']['netRealizedPnl'])


@pytest.mark.parametrize('opening,closing,expected', [('BUY', 'SELL', 'Long'), ('SELL', 'BUY', 'Short')])
def test_single_direction_label_is_preserved(opening, closing, expected):
    result, _ = render([fill(1, opening, 'OPEN'), fill(2, closing, 'CLOSE', links=[(1, 1)])])
    assert result['days'][0]['groups'][0]['side'] == expected
    assert result['stats']['totalTrades'] == result['stats']['matchedSegmentCount'] == 1


def test_one_execution_matching_multiple_lots_counts_detail_segments_not_execution_ids():
    result, snapshot = render([
        fill(1, 'BUY', 'OPEN'), fill(2, 'BUY', 'OPEN'),
        fill(3, 'SELL', 'CLOSE', quantity=2, links=[(1, 1), (2, 1)]),
    ])
    assert len({t['TransactionID'] for t in result['trades']}) == 1
    assert result['stats']['matchedSegmentCount'] == len(result['trades']) == 2
    assert result['stats']['totalTrades'] == snapshot['metrics']['tradeCount']


def test_empty_and_hard_unavailable_do_not_manufacture_segment_counts():
    for rows in ([], [fill(1, 'SELL', 'CLOSE', links=[(999, 1)])]):
        snapshot = PerformanceLedger(rows).snapshot()
        result = unavailable_calendar(snapshot, month_anchor=date(2026, 10, 1))
        assert result['stats']['matchedSegmentCount'] is None
        assert result['month_summary']['matchedSegmentCount'] is None
        assert result['days'] == result['trades'] == []


def test_partial_exit_has_matched_segment_without_completed_round():
    result, snapshot = render([
        fill(1, 'BUY', 'OPEN', quantity=2),
        fill(2, 'SELL', 'CLOSE', links=[(1, 1)]),
    ])
    assert snapshot['quality']['status'] == 'PARTIAL'
    assert result['stats']['totalTrades'] == result['month_summary']['tradeCount'] == 0
    assert result['stats']['matchedSegmentCount'] == result['month_summary']['matchedSegmentCount'] == 1
    assert result['days'][0]['groups'][0]['tradeTimes'] == 0
    assert result['days'][0]['groups'][0]['matchedSegmentCount'] == 1
    assert result['stats']['netPnl'] == 1


def test_three_partial_fills_share_one_opaque_completed_round_and_conserve_amounts():
    rows = [
        dict(fill(1, 'BUY', 'OPEN', quantity=100), symbol='QQQ', commission=1),
        dict(fill(2, 'SELL', 'CLOSE', quantity=40, links=[(1, 100)]), commission=0.4),
        dict(fill(3, 'SELL', 'CLOSE', quantity=40, links=[(1, 100)]),
             parent_order_id='2', commission=0.4),
        dict(fill(4, 'SELL', 'CLOSE', quantity=20, links=[(1, 100)]),
             parent_order_id='2', commission=0.2),
    ]
    for row in rows:
        row['account'] = 'PRIVATE_TEST_ACCOUNT'
        row['symbol'] = 'QQQ'
    result, snapshot = render(rows)
    trades = result['trades']
    assert len(trades) == 3
    assert len({t['RoundTripID'] for t in trades}) == 1
    assert trades[0]['RoundTripID'].startswith('round-')
    assert len(trades[0]['RoundTripID']) == len('round-') + 64
    assert 'PRIVATE_TEST_ACCOUNT' not in json.dumps(result)
    assert {t['RoundTripCompleted'] for t in trades} == {True}
    assert {t['RoundTripOpenDateTime'] for t in trades} == {'2026-10-15T14:01:00+00:00'}
    assert {t['RoundTripCloseDateTime'] for t in trades} == {'2026-10-15T14:04:00+00:00'}
    assert sum(t['Quantity'] for t in trades) == 100
    assert sum(t['Commission'] for t in trades) == pytest.approx(2)
    assert sum(t['GrossPnlRealized'] for t in trades) == pytest.approx(180)
    assert sum(t['FifoPnlRealized'] for t in trades) == pytest.approx(178)
    assert result['stats']['netPnl'] == 178
    assert result['stats']['totalTrades'] == snapshot['metrics']['tradeCount'] == 1
    assert result['stats']['matchedSegmentCount'] == 3
    reordered, _ = render(list(reversed(rows)))
    assert reordered == result


def test_multiple_entry_lots_share_round_without_collapsing_raw_allocations():
    result, _ = render([
        dict(fill(1, 'BUY', 'OPEN', quantity=40), commission=0.4),
        dict(fill(2, 'BUY', 'OPEN', quantity=60), commission=0.6),
        dict(fill(3, 'SELL', 'CLOSE', quantity=100, links=[(1, 40), (2, 60)]), commission=1),
    ])
    trades = result['trades']
    assert len(trades) == 2
    assert len({t['TransactionID'] for t in trades}) == 1
    assert len({t['EntryTransactionID'] for t in trades}) == 2
    assert len({t['RoundTripID'] for t in trades}) == 1
    assert {t['RoundTripOpenDateTime'] for t in trades} == {'2026-10-15T14:01:00+00:00'}
    assert sum(t['Quantity'] for t in trades) == 100
    assert sum(t['Commission'] for t in trades) == 2
    assert sum(t['GrossPnlRealized'] for t in trades) == 140
    assert sum(t['FifoPnlRealized'] for t in trades) == result['stats']['netPnl'] == 138


def test_partial_round_identity_remains_stable_when_final_fill_arrives():
    rows = [fill(1, 'BUY', 'OPEN', quantity=100),
            fill(2, 'SELL', 'CLOSE', quantity=40, links=[(1, 40)])]
    partial, _ = render(rows)
    before = partial['trades'][0]
    assert before['RoundTripID']
    assert before['RoundTripOpenDateTime'] == '2026-10-15T14:01:00+00:00'
    assert before['RoundTripCloseDateTime'] is None
    assert before['RoundTripCompleted'] is False
    assert partial['stats']['totalTrades'] == 0
    complete, _ = render([*rows, fill(3, 'SELL', 'CLOSE', quantity=60, links=[(1, 60)])])
    assert {t['RoundTripID'] for t in complete['trades']} == {before['RoundTripID']}
    assert complete['stats']['totalTrades'] == 1


def test_reopening_after_flat_is_a_distinct_round():
    result, _ = render([
        fill(1, 'BUY', 'OPEN'), fill(2, 'SELL', 'CLOSE', links=[(1, 1)]),
        fill(3, 'BUY', 'OPEN'), fill(4, 'SELL', 'CLOSE', links=[(3, 1)]),
    ])
    assert len({t['RoundTripID'] for t in result['trades']}) == 2
    assert result['stats']['totalTrades'] == 2


@pytest.mark.parametrize('field,value', [
    ('metrics_owner_id', 'other-owner'), ('package_version_id', 2),
    ('position_group_id', 2), ('contract_fingerprint', 'conid:2'),
])
def test_same_symbol_distinct_scopes_are_not_merged(field, value):
    result, _ = render([
        fill(1, 'BUY', 'OPEN'),
        dict(fill(2, 'BUY', 'OPEN'), **{field: value}),
        fill(3, 'SELL', 'CLOSE', links=[(1, 1)]),
        dict(fill(4, 'SELL', 'CLOSE', links=[(2, 1)]), **{field: value}),
    ])
    assert len({t['RoundTripID'] for t in result['trades']}) == 2
    assert result['stats']['totalTrades'] == 2


def test_reversal_keeps_long_and_short_rounds_and_allocation_fees_separate():
    result, _ = render([
        dict(fill(1, 'BUY', 'OPEN', quantity=100), commission=1),
        dict(fill(2, 'SELL', 'REVERSE', quantity=150), commission=1),
        dict(fill(3, 'BUY', 'CLOSE', quantity=50, links=[(2, 50)]), commission=1),
    ])
    trades = result['trades']
    assert len(trades) == len({t['RoundTripID'] for t in trades}) == 2
    assert {t['PositionSide'] for t in trades} == {'Long', 'Short'}
    assert sum(t['Quantity'] for t in trades) == 150
    assert sum(t['Commission'] for t in trades) == pytest.approx(3)
    assert sum(t['GrossPnlRealized'] for t in trades) == 50
    assert sum(t['FifoPnlRealized'] for t in trades) == pytest.approx(47)
    assert result['stats']['totalTrades'] == 2


def test_cross_day_api_metadata_uses_full_replay_but_preserves_daily_amounts(monkeypatch):
    from src.orders.performance_service import PerformanceService

    ledger = PerformanceLedger([
        dict(fill(1, 'BUY', 'OPEN', quantity=100),
             fill_time='2026-10-14T14:00:00Z', commission=1),
        dict(fill(2, 'SELL', 'CLOSE', quantity=40, links=[(1, 40)]),
             fill_time='2026-10-16T01:00:00Z', commission=0.4),
        dict(fill(3, 'SELL', 'CLOSE', quantity=60, links=[(1, 60)]),
             fill_time='2026-10-16T14:00:00Z', commission=0.6),
    ])
    ledger.reporting_policy = 'paper_matched_only'
    before = deepcopy(ledger.to_read_model())

    async def read_ledger(self, **kwargs):
        return ledger

    monkeypatch.setattr(PerformanceService, 'ledger', read_ledger)

    def day_result(day):
        return asyncio.run(calendar_snapshot(
            object(), start=day, end=day, month_anchor=date(2026, 10, 1),
            matched_reporting=True,
        ))

    first = day_result(date(2026, 10, 15))
    final = day_result(date(2026, 10, 16))
    a, b = first['trades'][0], final['trades'][0]
    assert a['RoundTripID'] == b['RoundTripID']
    assert a['RoundTripCloseDateTime'] == b['RoundTripCloseDateTime'] == '2026-10-16T14:00:00+00:00'
    assert a['RoundTripOpenDateTime'] == b['RoundTripOpenDateTime'] == '2026-10-14T14:00:00+00:00'
    assert a['TradeDate'] == '2026-10-15'  # UTC date alone would be wrong.
    assert a['RoundTripCompleted'] is False
    assert b['RoundTripCompleted'] is True
    assert a['Quantity'] == 40 and b['Quantity'] == 60
    assert a['Commission'] == pytest.approx(0.8)
    assert b['Commission'] == pytest.approx(1.2)
    assert first['stats']['netPnl'] == pytest.approx(39.2)
    assert final['stats']['netPnl'] == pytest.approx(118.8)
    assert first['stats']['totalTrades'] == 0 and final['stats']['totalTrades'] == 1
    assert ledger.to_read_model() == before


def test_missing_round_identity_is_not_inferred_from_entry_or_symbol():
    ledger = PerformanceLedger([
        fill(1, 'BUY', 'OPEN', quantity=2),
        fill(2, 'SELL', 'CLOSE', links=[(1, 1)]),
        fill(3, 'SELL', 'CLOSE', links=[(1, 1)]),
    ])
    snapshot = ledger.snapshot(reporting_policy='paper_matched_only')
    snapshot['events'][0].pop('roundId')
    snapshot['events'][1]['roundId'] = None
    before = deepcopy(snapshot)
    result = build_calendar(snapshot, month_anchor=date(2026, 10, 1), rounds_by_id=ledger.rounds)
    assert snapshot == before
    assert len(result['trades']) == 2
    for trade in result['trades']:
        assert trade['RoundTripID'] is None
        assert trade['RoundTripOpenDateTime'] is None
        assert trade['RoundTripCloseDateTime'] is None
        assert trade['RoundTripCompleted'] is False


def test_strict_opening_fee_rows_do_not_claim_a_completed_round():
    ledger = PerformanceLedger([
        dict(fill(1, 'BUY', 'OPEN'), commission=1),
        dict(fill(2, 'SELL', 'CLOSE', links=[(1, 1)]), commission=1),
    ])
    snapshot = ledger.snapshot()
    result = build_calendar(snapshot, month_anchor=date(2026, 10, 1), rounds_by_id=ledger.rounds)
    opening, closing = result['trades']
    assert opening['RoundTripID'] is None
    assert opening['RoundTripCompleted'] is False
    assert closing['RoundTripID'] and closing['RoundTripCompleted'] is True
    assert sum(t['Commission'] for t in result['trades']) == 2
    assert sum(t['FifoPnlRealized'] for t in result['trades']) == result['stats']['netPnl'] == -1
