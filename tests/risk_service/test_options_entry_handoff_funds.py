"""Actual funds are recaptured after slow retention, never retimestamped."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import utc_string
from src.risk_service.options_guardian import OptionGuardian


@pytest.mark.asyncio
@pytest.mark.parametrize('changed_lots', [False, True])
async def test_slow_retention_recaptures_real_funds_once_and_checks_quantity_agreement(monkeypatch, changed_lots):
    import src.risk_service.options_guardian as module
    original = datetime.now(timezone.utc)
    clock = [original]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):return clock[0]
    monkeypatch.setattr(module, 'datetime', Clock)
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    def account(at, lots):
        def fresh(now=None):
            if ((now or clock[0])-at).total_seconds() > 5:
                raise OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Original native funds expired')
        return N(observation=N(execution_target=target,as_of=utc_string(at)),
            ownership=N(lots=lots), require_fresh=fresh)
    first, second = account(original, []), account(original+timedelta(seconds=3), ['changed'] if changed_lots else [])
    details = N(entry_authorization=None, spec=N(basket_id='basket'), account_evidence=first,
        session=N(execution_target=target,protection_session_id='session',round_id='round',
            plan_hash='a'*64,guardian_epoch=1,status='PREPARED'))
    async def retain(*args, **kwargs):
        clock[0] += timedelta(seconds=3)
        return details
    repo = N(get=AsyncMock(return_value=details),record_inputs=AsyncMock(side_effect=retain))
    client = N(snapshot=AsyncMock(side_effect=[first,second]))
    guardian = OptionGuardian(repo,account=client,orders=N(protection_snapshot=AsyncMock(return_value=object())),instance_id='guardian')
    command = N(order_group=N(protection_session_id='session',execution_target=target))
    with patch('src.risk_service.options_entry.entry_authority', AsyncMock(return_value='native-claim')) as authorize:
        if changed_lots:
            with pytest.raises(OptionDomainError,match='ACCOUNT_CHECKPOINT_CHANGED'):
                await guardian.entry_authority(command,expected_version=1)
            authorize.assert_not_awaited()
        else:
            assert await guardian.entry_authority(command,expected_version=1) == 'native-claim'
            assert authorize.await_args.args[2] is second
    assert client.snapshot.await_count == 2
    repo.record_inputs.assert_awaited_once()
    assert first.observation.as_of == utc_string(original)
