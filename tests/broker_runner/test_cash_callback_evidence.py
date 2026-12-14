from datetime import datetime, timezone
from hashlib import sha256
import json

import pytest
from pydantic import ValidationError

from algo_trader_broker_sdk.cash_control import CashOrderQuery
from ati_shared_sdk.common.broker.trade_callbacks import TradeCallbackPage
from src.broker_runner.cash_callback_evidence import ib_cash_callback


def callback(source='orderStatusEvent', filled=0, account='DU_TEST', status='Cancelled', suffix='Z'):
    value = dict(adapter_id='ibkr_paper', client_order_id='sample', status=status,
        event_time='2026-12-11T15:30:00' + suffix, message=dict(source=source,
            order=dict(account=account, orderRef='sample', orderId=124, permId=1000, action='BUY',
                       orderType='LMT', tif='DAY', totalQuantity=4, lmtPrice=500.25),
            contract=dict(symbol='QQQ', conId=7654, secType='STK', currency='USD'),
            status=dict(status=status, filled=filled, permId=1000)))
    raw = json.dumps(value)
    return dict(payload=raw, payload_hash=sha256(raw.encode()).hexdigest(),
                received_at=datetime(2026, 12, 11, 15, 31, tzinfo=timezone.utc))


def query():
    return CashOrderQuery('options/1.0', 'b' * 64, 'profile', 1, 'acct', 'paper',
                          'sample', '124', 'IBKR:7654', 'QQQ', 'BUY', '4', '500.25', 'DAY')


@pytest.mark.parametrize("suffix", ["Z", "+00:00"])
def test_cash_terminal_only_uses_a_matching_native_callback_with_explicit_quantity(suffix):
    proof = ib_cash_callback(query(), 'DU_TEST', callback(filled=2, suffix=suffix))
    assert proof.state.broker_order_id == 'IBKR_PERM_ID:1000'
    assert proof.state.status == 'CANCELLED' and proof.state.filled_quantity == '2'
    assert proof.state.observed_at == '2026-12-11T15:30:00Z'
    for record in (callback(filled=None), callback(filled=5), callback(account='DU_OTHER'),
                   callback(source='poll.completed_orders'), callback(filled=2, status='Filled')):
        assert ib_cash_callback(query(), 'DU_TEST', record) is None


def test_retained_delivery_detects_gaps_and_changed_payloads():
    record = callback()
    item = dict(sequence=2, json_payload=record['payload'], payload_hash=record['payload_hash'])
    assert TradeCallbackPage(after=1, items=[item]).items[0].payload()['client_order_id'] == 'sample'
    with pytest.raises(ValidationError):
        TradeCallbackPage(after=0, items=[item])
    with pytest.raises(ValidationError):
        TradeCallbackPage(after=1, items=[item | dict(json_payload='{}')])
