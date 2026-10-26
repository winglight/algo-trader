import logging

import pytest

from algo_trader_broker_sdk import BrokerConnectionError
from src.broker_runner.options_routes import _log_native_read_failure


@pytest.mark.parametrize('kind,expected', [('ORDER_DETAIL', 'ORDER_DETAIL'),
    ('/v2/orders/private-native-id', 'UNKNOWN'), (None, 'UNKNOWN')])
def test_read_failure_log_accepts_only_fixed_resource_categories(caplog, kind, expected):
    error = BrokerConnectionError('private-native-body', details={
        'resource_kind': kind, 'error_type': 'HTTPStatusError', 'status_code': 404,
        'url': 'private-url', 'account_id': 'private-account', 'response': 'private-response'})
    with caplog.at_level(logging.WARNING, logger='src.broker_runner.options_routes'):
        assert _log_native_read_failure('option_account_state', error) == expected
    assert f'resource_kind={expected}' in caplog.text
    assert 'error_type=HTTPStatusError status_code=404' in caplog.text
    assert 'private-' not in caplog.text
