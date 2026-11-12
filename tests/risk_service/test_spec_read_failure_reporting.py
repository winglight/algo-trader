"""Exercise the exact service failure branch without starting application services.

This isolated test compiles the named method from its source AST. It does not
replace loader/client behavior and never creates a broker or Redis connection.
"""
import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


def service_method(name):
    tree = ast.parse((Path(__file__).parents[2] / 'src/risk_service/service.py').read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'RiskService')
    method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), method],type_ignores=[])
    logger = Mock()
    clock = [datetime(2026,11,12,tzinfo=timezone.utc)]
    class Clock:
        @classmethod
        def now(cls, tz): return clock[0]
    scope={'asyncio':asyncio,'datetime':Clock,'timezone':timezone,'LOGGER':logger}
    exec(compile(ast.fix_missing_locations(module),'<exact RiskService method>','exec'),scope)
    return scope[name], logger, clock


@pytest.mark.asyncio
async def test_repeated_snapshot_failures_still_close_gate_but_bound_tracebacks():
    method, logger, clock = service_method('_ensure_spec_position_management_for_context')
    service=SimpleNamespace(_normalize_symbol=lambda v:v,
        _spec_runtime_loader=AsyncMock(side_effect=RuntimeError('unavailable')),
        _spec_atr_subscription_targets_for_symbol=lambda s:(),_has_extended_hours_exit=lambda s:False,
        _spec_runtime_snapshot_unavailable=set(),_spec_runtime_read_failures={})
    for _ in range(100):await method(service,SimpleNamespace(symbol='MNQ'))
    assert service._spec_runtime_snapshot_unavailable=={'MNQ'}
    assert logger.exception.call_count==1
    clock[0]+=timedelta(seconds=60)
    await method(service,SimpleNamespace(symbol='MNQ'))
    assert logger.exception.call_count==2
    assert logger.exception.call_args.args[-1]==100
    assert service._spec_runtime_snapshot_unavailable=={'MNQ'}
    service._spec_runtime_loader=AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):await method(service,SimpleNamespace(symbol='MNQ'))
    assert service._spec_runtime_snapshot_unavailable=={'MNQ'}


@pytest.mark.asyncio
async def test_explicit_successful_refresh_clears_failure_reporting_and_unavailable():
    method, logger, clock = service_method('reload_spec_runtime_for_symbols')
    service=SimpleNamespace(_normalize_symbol=lambda v:v,
        _spec_runtime_loader=AsyncMock(return_value=False),
        _spec_atr_subscription_targets_for_symbol=lambda s:(),_has_extended_hours_exit=lambda s:False,
        _spec_runtime_snapshot_unavailable={'MNQ'},_spec_runtime_read_failures={'MNQ':(clock[0],8)},
        request_session_review=Mock())
    assert await method(service,['MNQ'])=={'MNQ':False}
    assert not service._spec_runtime_snapshot_unavailable
    assert not service._spec_runtime_read_failures
    service._spec_runtime_snapshot_unavailable.add('MNQ')
    service._spec_runtime_loader.side_effect=RuntimeError('still unavailable')
    with pytest.raises(RuntimeError):await method(service,['MNQ'])
    assert service._spec_runtime_snapshot_unavailable=={'MNQ'}
