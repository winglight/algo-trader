"""Calendar counts distinguish completed rounds from matched detail segments."""
from copy import deepcopy
from datetime import date

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.performance_calendar import build_calendar, unavailable_calendar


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
    result = build_calendar(snapshot, month_anchor=date(2026, 10, 1))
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
