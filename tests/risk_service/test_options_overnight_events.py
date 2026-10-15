import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
import importlib.util
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.schedule import ny_date
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.orders.test_options_groups_mariadb import inputs
from tests.orders.test_options_journal_push import until
from tests.risk_service.test_options_runtime_events import runtime


def carry():
    now = datetime.now(timezone.utc)
    return N(overnight_approval=dict(from_day=ny_date(now), default_due_at=utc_string(now+timedelta(minutes=5))),
        active_close_intent_id=None, session=N(status='ARMED', execution_target='target'))


@pytest.mark.asyncio
async def test_carry_reviews_coalesce_real_changes_and_stop_completely_when_idle(monkeypatch):
    actor = runtime()
    details = carry()
    actor.details['session'] = details
    actor.guardian.repository.get.return_value = details
    actor.track, actor.enqueue = AsyncMock(), Mock()
    release = asyncio.Event()
    async def compute(*args):
        await release.wait()
        return details
    review = AsyncMock(side_effect=compute)
    monkeypatch.setattr('src.risk_service.options_overnight.review', review)
    try:
        for _ in range(20):
            actor.request_review('session')
        await until(lambda: review.await_count == 1)
        for _ in range(20):
            actor.request_review('session')
        assert review.await_count == 1
        release.set()
        await until(lambda: review.await_count == 2)
        await until(lambda: not actor.review_tasks)
        for _ in range(20):
            await asyncio.sleep(0)
        assert review.await_count == 2 and actor.guardian.repository.get.await_count == 2
        actor.guardian.account.snapshot.assert_not_awaited()
    finally:
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('expired', [False, True])
async def test_carry_review_uses_actual_six_node_pricer_and_keeps_source_time(monkeypatch, expired):
    from src.risk_service import options_overnight as module
    from ati_shared_sdk.common.options.canonical import utc_datetime
    path = Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/test_model_pricing.py'
    fixture_spec = importlib.util.spec_from_file_location('overnight_model_fixture', path)
    fixture = importlib.util.module_from_spec(fixture_spec)
    fixture_spec.loader.exec_module(fixture)
    started = utc_datetime('2026-10-05T14:00:00Z')
    class Clock:
        current = started
        @classmethod
        def now(cls, tz): return cls.current
    monkeypatch.setattr(module, 'datetime', Clock)
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='a', profile_id='p', expected_generation=1)
    original, _ = inputs(target)
    spec = N(legs=original.legs, bindings=original.bindings, groups=2, valuation_scenario=None,
        exit_policy=N(overnight='REVIEW_DAILY', due_at='2026-10-09T19:45:00Z'),
        entry_policy=N(max_quote_age_ms=3000, max_leg_skew_ms=1000, schedule=N(valid_to='2026-10-09',
            close_buffer_minutes=15, stress_spot_percent='2', stress_iv_points='5', stress_budget_cash='10000')))
    details = N(spec=spec, active_close_intent_id=None, recovery=None, orders_evidence=None,
        entry_authorization=None, exit_policy_override=None, session=N(status='ARMED', execution_target=target, plan_hash='a'*64,
            actual_legs=[N(leg_id=leg.leg_id, signed_contracts=leg.ratio*2, model_dump=lambda **kwargs: {}) for leg in spec.legs]))
    spec.exit_policy.model_dump = lambda **kwargs: {'overnight':'REVIEW_DAILY'}
    model = N(observed_at=utc_string(started), expires_at=utc_string(started+timedelta(seconds=3)),
        model_inputs=fixture.inputs_for(spec.legs), market=N(feed='OPRA', quotes=[N(contract_id=leg.contract.contract_id,
            bid='3' if leg.ratio>0 else '1', ask='3.1' if leg.ratio>0 else '1.1', bid_size=10, ask_size=10,
            provider=target.broker, feed='OPRA', reference_pricing_allowed=False, quality='EXECUTABLE',
            as_of=utc_string(started), received_at=utc_string(started)) for leg in spec.legs]))
    model.model_dump = lambda **kwargs: {'evidence_class':'SYNTHETIC_TEST', 'observed_at':model.observed_at,
        'expires_at':model.expires_at}
    def calendar(day):
        value = N(reason_codes=[], due_at=day+'T19:45:00Z', query=N(trade_date=day),
            calendar={'sessions':[{'session_open_at':day+'T13:30:00Z'}]})
        value.model_dump = lambda **kwargs: {'query':{'trade_date':day}, 'due_at':value.due_at}
        return value
    repo = N(retain_overnight_review=AsyncMock(side_effect=lambda details, report: report))
    guardian = N(repository=repo, market=N(calendar=AsyncMock(side_effect=[calendar('2026-10-05'), calendar('2026-10-06')]),
        model_inputs=AsyncMock(return_value=model)))
    real_stress = module.stress_rows
    def compute(*args):
        result = real_stress(*args)
        if expired: Clock.current = started+timedelta(seconds=3)
        return result
    monkeypatch.setattr(module, 'stress_rows', compute)
    if expired:
        with pytest.raises(OptionDomainError, match='OVERNIGHT_MODEL_EXPIRED'):
            await module.review(guardian, details)
        repo.retain_overnight_review.assert_not_awaited()
    else:
        report = await module.review(guardian, details)
        assert report['allowed'] and len(report['rows']) == 6
        assert report['checked_at'] == model.observed_at
        assert report['model_evidence']['expires_at'] == model.expires_at
        assert report['from_day'] == '2026-10-05' and report['next_day'] == '2026-10-06'


@pytest.mark.asyncio
async def test_real_closing_checkpoint_runs_once_and_failed_model_revokes_carry(monkeypatch):
    actor = runtime()
    details = carry()
    actor.details['session'] = details
    actor.guardian.repository.get.return_value = details
    actor.guardian.repository.revoke_overnight = AsyncMock(return_value=details)
    actor.track, actor.enqueue = AsyncMock(), Mock()
    review = AsyncMock(side_effect=OptionDomainError('MODEL_INPUT_UNAVAILABLE', 'No current native model input'))
    monkeypatch.setattr('src.risk_service.options_overnight.review', review)
    try:
        deadline = datetime.now(timezone.utc)+timedelta(milliseconds=10)
        actor.schedule('session', 'carry_checkpoint', deadline)
        await until(lambda: review.await_count == 1 and not actor.review_tasks)
        actor.schedule('session', 'carry_checkpoint', deadline)
        for _ in range(20):
            await asyncio.sleep(0)
        review.assert_awaited_once_with(actor.guardian, details)
        actor.guardian.repository.revoke_overnight.assert_awaited_once_with('session', 'target', 'MODEL_INPUT_UNAVAILABLE')
        actor.guardian.account.snapshot.assert_not_awaited()
    finally:
        await actor.close()
