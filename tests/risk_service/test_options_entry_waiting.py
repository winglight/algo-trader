"""Transient observations do not consume a confirmed monitoring command."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone

import pytest
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.risk_service.options_entry_resolution import outcome


@pytest.fixture(autouse=True)
def monitoring_clock(monkeypatch):
    class Clock:
        current = datetime(2026, 10, 5, 14, 1, tzinfo=timezone.utc)
        @classmethod
        def now(cls, tz): return cls.current
    monkeypatch.setattr('src.risk_service.options_entry_resolution.datetime', Clock)
    return Clock


def request():
    wire = json.loads((Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec']
    spec = OptionExecutionSpec.model_validate(wire)
    return OptionEntryRequest(context=spec.execution_target, spec=spec, command_id='monitor-entry',
        round_id='monitor-round', order_group_id='monitor-group', intent_id='monitor-intent')


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['ENTRY_QUOTE_INVALID', 'GREEKS_MISSING', 'GREEKS_STALE', 'MODEL_INPUT_STALE', 'MODEL_QUOTE_TIME_SKEW',
    'QUOTE_MISSING', 'UNDERLYING_QUOTE_MISSING', 'ACCOUNT_SNAPSHOT_STALE', 'SESSION_QUOTE_REQUIRED',
    'ENTRY_INPUTS_UNAVAILABLE', 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'GUARDIAN_ORDERS_UNAVAILABLE',
    'ADMISSION_WRITERS_INCOMPLETE', 'ADMISSION_EVIDENCE_EXPIRED', 'ACCOUNT_CAPABILITIES_EXPIRED',
    'BASELINE_RISK_EVIDENCE_UNAVAILABLE', 'BASELINE_RISK_EVIDENCE_STALE',
    'BROKER_PREVIEW_UNAVAILABLE', 'EXPOSURE_ESTIMATE_EXPIRED', 'FEE_ESTIMATE_UNAVAILABLE'])
async def test_transient_quote_observation_waits_without_a_terminal_fence(code):
    entry = request()
    service = SimpleNamespace(prepare=AsyncMock(side_effect=OptionDomainError(code, 'Observation unavailable')))
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(return_value=None)) as resolve:
        result = await outcome(service, entry)
    assert result.state == 'WAITING' and result.reasons == [code] and result.request == entry
    assert resolve.await_count == 2
    assert all(not call.kwargs for call in resolve.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['MODEL_INPUT_CHANGED', 'EXECUTION_TARGET_CHANGED', 'TARGET_EXPIRED', 'ENTRY_WINDOW_CLOSED',
    'ACCOUNT_RECONCILIATION_REQUIRED', 'BUYING_POWER_INSUFFICIENT', 'NATIVE_ORDER_REJECTED'])
async def test_changed_identity_or_expired_permission_still_creates_terminal_fence(code):
    entry = request(); terminal = object()
    service = SimpleNamespace(prepare=AsyncMock(side_effect=OptionDomainError(code, 'Rejected')))
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(side_effect=[None, terminal])) as resolve:
        assert await outcome(service, entry) is terminal
    assert resolve.await_args.kwargs == dict(state='REJECTED', reasons=[code])


@pytest.mark.asyncio
async def test_concurrent_cancellation_wins_over_transient_wait():
    entry = request(); canceled = object()
    service = SimpleNamespace(prepare=AsyncMock(side_effect=OptionDomainError('MODEL_INPUT_STALE', 'Expired')))
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(side_effect=[None, canceled])):
        assert await outcome(service, entry) is canceled


@pytest.mark.asyncio
async def test_fee_wait_reuses_command_and_cancellation_never_reprepares():
    entry = request()
    service = SimpleNamespace(prepare=AsyncMock(side_effect=OptionDomainError('FEE_ESTIMATE_UNAVAILABLE', 'Missing native fee')))
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(return_value=None)) as resolve:
        for _ in range(3):
            result = await outcome(service, entry)
            assert result.state == 'WAITING' and result.request.command_id == entry.command_id
            assert result.preparation is None
        assert all(not call.kwargs for call in resolve.await_args_list)
    canceled = object()
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(return_value=canceled)) as resolve:
        assert await outcome(service, entry, cancel=True) is canceled
        assert resolve.await_args.kwargs == dict(state='CANCELED', reasons=['ENTRY_CANCELED_BEFORE_PREPARATION'])
    assert service.prepare.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('code',['MODEL_INPUT_STALE','GREEKS_MISSING','GREEKS_STALE','FEE_ESTIMATE_UNAVAILABLE'])
async def test_stale_quotes_cannot_keep_an_expired_monitor_alive(monitoring_clock,code):
    monitoring_clock.current = datetime(2026, 10, 5, 20, tzinfo=timezone.utc)
    entry = request(); terminal = object()
    service = SimpleNamespace(prepare=AsyncMock(side_effect=OptionDomainError(code, 'Expired')))
    with patch('src.risk_service.options_entry_resolution.resolve', AsyncMock(side_effect=[None, None, terminal])) as resolve:
        assert await outcome(service, entry) is terminal
    assert resolve.await_args.kwargs == dict(state='REJECTED', reasons=['ENTRY_WINDOW_CLOSED'])

