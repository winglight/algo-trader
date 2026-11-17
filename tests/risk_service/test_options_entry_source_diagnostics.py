"""Source timing is observable without logging financial payloads or changing guards."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.options_entry_diagnostics import source_timing, log_source_timing
from src.risk_service.options_guardian import OptionGuardian


NOW = datetime(2026, 11, 13, 19, 9, 34, tzinfo=timezone.utc)


def account():
    return N(observation=N(as_of=utc_string(NOW-timedelta(seconds=4)), received_at=utc_string(NOW-timedelta(seconds=3)),
        cash_available='SECRET_BALANCE', account_id='SECRET_ID'),
        ownership=N(as_of=utc_string(NOW-timedelta(seconds=1))),
        capabilities=N(valid_until=utc_string(NOW+timedelta(seconds=30))), require_fresh=lambda *args:None)


def test_source_projection_exposes_only_clocks_and_fixed_state_codes():
    value = account()
    details = N(session=N(status='RECOVERING', execution_target='SECRET_ID'), account_evidence=None,
        health_reasons=['ACCOUNT_EVIDENCE_UNAVAILABLE', 'SECRET PRIVATE PAYLOAD'])
    command = N(expires_at=utc_string(NOW+timedelta(seconds=4)), signed_limit='SECRET_PRICE')
    before = (value.observation.as_of, value.ownership.as_of, command.expires_at)
    result = source_timing(value, details, command, phase='CLAIM', stage='AUTHORITY_REFUSED',
        code='PROTECTION_NOT_READY', at=NOW)
    assert result['funds_age_ms'] == 4000 and result['ownership_age_ms'] == 1000
    assert result['funds_as_of'] == before[0] and result['command_expires_at'] == before[2]
    assert result['account_present'] and not result['protection_account_present']
    assert result['health_reasons'] == ['ACCOUNT_EVIDENCE_UNAVAILABLE']
    assert 'SECRET' not in str(result)
    assert before == (value.observation.as_of, value.ownership.as_of, command.expires_at)


def test_missing_or_malformed_source_clocks_and_diagnostic_failure_do_not_escape(caplog):
    value = account()
    value.observation.as_of = 'SECRET_INVALID_CLOCK'
    projected = source_timing(value, None, None, phase='private', stage='SECRET_STAGE', code='SECRET code', at=NOW)
    assert projected['funds_as_of'] is None and projected['funds_age_ms'] is None
    assert projected['phase'] == projected['stage'] == 'UNKNOWN' and projected['code'] is None
    with patch('src.risk_service.options_entry_diagnostics.source_timing', side_effect=RuntimeError('SECRET_FAILURE')):
        log_source_timing(value, None, None, phase='CLAIM', stage='AUTHORITY_REFUSED')
    assert 'source timing unavailable' in caplog.text and 'SECRET' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('fails_before_snapshot', [False, True])
async def test_claim_source_failure_preserves_the_exact_exception_and_never_logs_private_message(caplog, fails_before_snapshot):
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='PRIVATE_ACCOUNT', profile_id='fixture', expected_generation=1)
    value = account()
    details = N(entry_authorization=None, account_evidence=value, health_reasons=[], spec=N(basket_id='fixture'),
        session=N(execution_target=target, protection_session_id='private-session', round_id='private-round',
            plan_hash='a'*64, guardian_epoch=1, status='PREPARED'))
    refused = OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'SECRET_BROKER_ERROR_MESSAGE')
    repository = N(get=AsyncMock(return_value=details), record_inputs=AsyncMock(return_value=details))
    client = N(snapshot=AsyncMock(side_effect=refused if fails_before_snapshot else None, return_value=value))
    orders = N(protection_snapshot=AsyncMock(return_value=object()))
    guardian = OptionGuardian(repository, account=client, orders=orders, instance_id='private-guardian')
    command = N(order_group=N(protection_session_id='private-session', execution_target=target),
        expires_at=utc_string(NOW+timedelta(seconds=4)), signed_limit='SECRET_PRICE')
    with patch('src.risk_service.options_entry.entry_authority', AsyncMock(side_effect=refused)) as authority:
        with pytest.raises(OptionDomainError) as caught:
            await guardian.entry_authority(command, expected_version=1)
    assert caught.value is refused
    client.snapshot.assert_awaited_once_with(target, refresh=True)
    assert authority.await_count == (0 if fails_before_snapshot else 1)
    assert 'ACCOUNT_REQUEST_REFUSED' in caplog.text if fails_before_snapshot else 'AUTHORITY_REFUSED' in caplog.text
    assert 'SECRET' not in caplog.text and 'PRIVATE_ACCOUNT' not in caplog.text
    assert 'private-session' not in caplog.text and 'private-guardian' not in caplog.text
