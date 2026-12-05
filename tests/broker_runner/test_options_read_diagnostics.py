import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from algo_trader_broker_sdk import BrokerConnectionError
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionHistoryPage, OptionHistoryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_routes import _log_native_read_failure, read_native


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


@pytest.mark.asyncio
@pytest.mark.parametrize('cause,expected_type,timed_out', [
    (TimeoutError, 'TimeoutError', True),
    (ConnectionError, 'BrokerConnectionError', False),
])
async def test_option_history_read_preserves_a_confirmed_timeout_cause(monkeypatch, caplog, cause, expected_type, timed_out):
    binding = BrokerOptionBinding('ibkr', 'fixture', 'paper', 'account', 'opt_' + 'b' * 64,
        'native-id', 'fixture-symbol', 'SMART', '2026-12-04T19:00:00Z', 'metadata')
    query = OptionHistoryRequest('options/1.0', 'a' * 64, 'profile', 1, 'account', 'paper',
        (binding,), 'provider_native', 'RESEARCH', 30000, 2000, 'BAR', '2026-12-04T20:00:00Z',
        '2026-12-04T21:00:00Z', 'raw', None, 60)

    async def fail(_query):
        try:
            raise cause('private-provider-error')
        except cause as original:
            raise BrokerConnectionError('private-adapter-error') from original

    active = SimpleNamespace(adapter_id='ibkr', bind_option_account=Mock(), option_history=AsyncMock(side_effect=fail))
    runtime = SimpleNamespace(current_account=AsyncMock(return_value=(active, SimpleNamespace(broker='IBKR'))))
    monkeypatch.setattr('src.broker_adapters.options.state_extension', lambda _: SimpleNamespace())
    with pytest.raises(OptionDomainError) as caught:
        await read_native(SimpleNamespace(state=SimpleNamespace()), runtime, query, OptionHistoryPage, 'option_history')
    assert caught.value.code == 'BROKER_CONNECTION_UNAVAILABLE' and caught.value.status == 503
    assert 'resource_kind=OPTION_HISTORY' in caught.value.message
    assert ('timed out' in caught.value.message) == timed_out
    assert f'resource_kind=OPTION_HISTORY error_type={expected_type}' in caplog.text
    assert 'private-' not in caught.value.message and 'private-' not in caplog.text
    active.option_history.assert_awaited_once_with(query)
