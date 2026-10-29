from types import SimpleNamespace

import pytest

from src.strategy_spec_service.service import StrategySpecService


def sessions(*, metadata=None, bindings=None, symbol_override=None):
    spec = SimpleNamespace(data_subscription_spec=SimpleNamespace(subscriptions=[SimpleNamespace(
        symbol='QQQ', stream='bars', timeframe='5m', metadata=metadata or {})]))
    return StrategySpecService._risk_runtime_exit_sessions(spec, {
        'subscription_bindings': bindings or [], 'symbol_override': symbol_override})


def test_live_qqq_binding_without_bar_use_rth_keeps_runtime_eth_default():
    assert sessions(bindings=[{'symbol': 'QQQ', 'stream': 'bars', 'timeframe': '5m',
                              'metadata': {'assetClass': 'ETF'}}]) == {'QQQ': 'ETH'}


@pytest.mark.parametrize('use_rth,expected', [(True, 'RTH'), (False, 'ETH'), ('true','RTH'), ('false','ETH')])
def test_effective_binding_overrides_imported_session(use_rth, expected):
    assert sessions(metadata={'session': 'ETH'}, bindings=[{
        'symbol':'QQQ','stream':'bars','timeframe':'5m','barUseRth':use_rth}]) == {'QQQ':expected}


def test_explicit_rth_and_symbol_override_are_preserved():
    assert sessions(metadata={'session':'RTH'}, symbol_override='SPY') == {'SPY':'RTH'}


def test_conflicting_bindings_do_not_authorize_eth():
    assert sessions(bindings=[{'symbol':'QQQ','stream':'bars','timeframe':'5m','barUseRth':v}
                              for v in (True,False)]) == {'QQQ':'CONFLICT'}


def test_fixed_clock_registration_does_not_require_qualified_calendar_binding():
    clock = {'timezone': 'America/New_York', 'open': '09:30', 'close': '16:00',
             'weekdays': [0, 1, 2, 3, 4]}
    spec = SimpleNamespace(risk_management_spec={'rules': {'position': [{
        'type': 'no_overnight_positions', 'params': {'fixedSession': clock,
        'noEntryBeforeCloseMinutes': 30, 'forceCloseBeforeCloseMinutes': 15}}]}})
    metadata = StrategySpecService._risk_runtime_session_metadata(spec, deployment={})
    assert metadata == {'sessionCalendarStatus': 'fixed_clock',
                        'sessionCalendarSources': [], 'fixedSession': clock}
