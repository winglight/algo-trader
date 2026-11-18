"""A deterministic in-memory interleaving of the production reducers; no DB/broker IO."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
import ati_shared_sdk

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.protection import ProtectionDetails, ProtectionOrdersEvidence
from src.risk_service.options_entry import original_opening_ready
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import ACCOUNT_UNOBSERVED, OptionProtectionRepository
from tests.risk_service.test_settings_backed_admission import snapshot


def scenario():
    fixture = Path(ati_shared_sdk.__file__).resolve().parents[2]/'tests/options/fixtures/golden-lifecycle.json'
    golden = json.loads(fixture.read_text())
    spec = OptionExecutionSpec.model_validate(golden['plan']['spec'])
    now = utc_datetime(spec.entry_policy.valid_from)
    fresh = snapshot(target=spec.execution_target, now=now)
    details = ProtectionDetails(session=golden['protection_at_prepare'], spec=spec, reservation_id='fixture-reservation',
        health_reasons=[], active_close_intent_id=None, close_reason=None, requested_groups=None, account_evidence=fresh)
    group = dict(golden['order_groups'][0], status='PENDING')
    wire = dict(query=dict(context=spec.execution_target.model_dump(mode='json'),
        protection_session_id=details.session.protection_session_id, basket_id=spec.basket_id,
        round_id=details.session.round_id, plan_hash=details.session.plan_hash), ownership=fresh.ownership.model_dump(mode='json'),
        financial_sequence=0, raw_sequence=0, groups=[dict(order_group=group,resource_version=1,active_close=False,progress_reasons=[])], lots=[])
    observed = ProtectionOrdersEvidence(**wire, checkpoint=digest(wire))
    lock = asyncio.Lock()
    @asynccontextmanager
    async def sessions():
        async with lock:
            yield None
    class Repository(OptionProtectionRepository):
        def __init__(self):
            super().__init__(N(sessions=sessions, _lock=AsyncMock()))
            self.value = details
            self.clock = now
        async def _read(self, *args, **kwargs): return self.value
        async def _writer(self, *args): pass
        async def _now(self, session): return self.clock
        async def _save(self, session, value, operation, **kwargs):
            self.value = value
            return value
    repository = Repository()
    command = N(order_group=N(order_group_id=group['order_group_id'],protection_session_id=details.session.protection_session_id,
        execution_target=spec.execution_target))
    guardian = OptionGuardian(repository, account=N(snapshot=AsyncMock(return_value=fresh)),
        orders=N(sync_events=AsyncMock(), protection_snapshot=AsyncMock(return_value=observed)), instance_id=details.session.guardian_owner)
    return repository, observed, fresh, command, guardian


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit_failure', [False, True])
async def test_quote_omission_preserves_fresh_claim_but_explicit_failure_clears_it_before_prepared_guard(explicit_failure, monkeypatch):
    repository, observed, fresh, command, guardian = scenario()
    details, spec = repository.value, repository.value.spec
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):return utc_datetime(fresh.observation.as_of)
    monkeypatch.setattr('src.risk_service.options_guardian.datetime', Clock)
    saved, overwritten = asyncio.Event(), asyncio.Event()
    original_record = repository.record_inputs
    async def record(orders, account, **kwargs):
        result = await original_record(orders, account, **kwargs)
        if account is fresh:
            assert result.session.status == 'PREPARED' and result.account_evidence == fresh
            saved.set()
            await overwritten.wait()
        return result
    repository.record_inputs = record
    async def quote_tick():
        await saved.wait()
        await repository.record_inputs(observed, None if explicit_failure else ACCOUNT_UNOBSERVED,
            owner=details.session.guardian_owner, epoch=1)
        overwritten.set()
    async def final_guard(repo, command, account, **kwargs):
        assert account is fresh and account.complete
        assert (repo.value.account_evidence is None) is explicit_failure
        assert repo.value.session.status == ('RECOVERING' if explicit_failure else 'PREPARED')
        require(original_opening_ready(repo.value, command), 'PROTECTION_NOT_READY', 'Original prepared guard refuses the observed race.')
        return 'prepared-state-observed; no financial authority issued by this fixture'
    original_clock = fresh.observation.as_of
    with patch('src.risk_service.options_entry.entry_authority', final_guard):
        tick = asyncio.create_task(quote_tick())
        async with asyncio.timeout(1):
            if explicit_failure:
                with pytest.raises(OptionDomainError, match='PROTECTION_NOT_READY'):
                    await guardian.entry_authority(command, expected_version=1)
            else:
                await guardian.entry_authority(command, expected_version=1)
            await tick
    assert fresh.observation.as_of == original_clock
    assert (repository.value.account_evidence is None) is explicit_failure
    assert ('ACCOUNT_EVIDENCE_UNAVAILABLE' in repository.value.health_reasons) is explicit_failure
    assert repository.value.spec == spec and not repository.value.session.actual_legs[0].signed_contracts


@pytest.mark.asyncio
@pytest.mark.parametrize('fresh_first', [False, True])
async def test_omission_and_independent_fresh_account_merge_in_both_orders_without_serializing_the_marker(fresh_first):
    repository, observed, fresh, command, guardian = scenario()
    repository.value = repository._change(repository.value, account_evidence=None, session={'status':'RECOVERING'})
    for value in ([fresh, ACCOUNT_UNOBSERVED] if fresh_first else [ACCOUNT_UNOBSERVED, fresh]):
        await repository.record_inputs(observed, value, owner=guardian.instance_id, epoch=1)
    assert repository.value.account_evidence == fresh
    assert original_opening_ready(repository.value, command)
    assert repository.value.account_evidence.observation.as_of == fresh.observation.as_of
    json.dumps(repository.value.model_dump(mode='json'))


@pytest.mark.asyncio
async def test_omitted_account_never_renews_expired_funds_or_hides_unresolved_ownership():
    repository, observed, fresh, command, guardian = scenario()
    repository.clock += timedelta(seconds=6)
    await repository.record_inputs(observed, ACCOUNT_UNOBSERVED, owner=guardian.instance_id, epoch=1)
    assert repository.value.account_evidence == fresh
    assert 'ACCOUNT_SNAPSHOT_STALE' in repository.value.health_reasons
    assert not original_opening_ready(repository.value, command)
    repository.clock -= timedelta(seconds=6)
    wire = observed.model_dump(mode='json', exclude={'checkpoint'})
    group = wire['groups'][0]
    group['progress_reasons'] = ['ORDER_EVENTS_UNRESOLVED']
    wire['ownership'].update(complete=False, quality_reasons=['ORDER_EVENTS_UNRESOLVED'],
                             unresolved_order_refs=[group['order_group']['order_group_id']])
    unresolved = ProtectionOrdersEvidence(**wire, checkpoint=digest(wire))
    await repository.record_inputs(unresolved, ACCOUNT_UNOBSERVED, owner=guardian.instance_id, epoch=1)
    assert 'ORDER_EVENTS_UNRESOLVED' in repository.value.health_reasons
    assert not original_opening_ready(repository.value, command)


@pytest.mark.asyncio
async def test_wrong_account_context_is_rejected_without_modifying_retained_source():
    repository, observed, fresh, command, guardian = scenario()
    other = snapshot(target=fresh.observation.execution_target.model_copy(update={'account_id':'synthetic-other'}), now=repository.clock)
    original = repository.value
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await repository.record_inputs(observed, other, owner=guardian.instance_id, epoch=1)
    assert repository.value == original


@pytest.mark.asyncio
async def test_unobserved_tick_does_not_read_account_but_explicit_source_failure_still_clears_it():
    repository, observed, fresh, command, guardian = scenario()
    guardian.account.snapshot.side_effect = OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Synthetic stale source')
    await guardian.observe(repository.value, refresh_account=False, account_update=ACCOUNT_UNOBSERVED)
    guardian.account.snapshot.assert_not_awaited()
    assert repository.value.account_evidence == fresh
    await guardian.observe(repository.value, refresh_account=False)
    guardian.account.snapshot.assert_awaited_once_with(fresh.observation.execution_target, refresh=False)
    assert repository.value.account_evidence is None
    assert not original_opening_ready(repository.value, command)
