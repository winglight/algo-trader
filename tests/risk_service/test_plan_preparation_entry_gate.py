"""Read-only preparation must not mint or require entry authority."""
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from src.risk_service.plan_preparation import review_preparation
from src.risk_service.options_guardian import OptionGuardian


def request():
    raw = json.loads((Path(__file__).resolve().parents[1] / 'orders/fixtures/options-journal.json').read_text())
    spec = OptionExecutionSpec.model_validate(raw['spec'])
    return OptionEntryRequest(context=spec.execution_target, spec=spec, assessment_phase='PLAN_REVIEW',
        command_id='read-only', round_id='no-round', order_group_id='no-order', intent_id='no-intent')


def service(enabled=False):
    dump = N(model_dump=lambda **_: {})
    calendar = N(expires_at=utc_string(datetime.now(timezone.utc) + timedelta(minutes=1)), model_dump=lambda **_: {})
    market = N(calendar=AsyncMock(return_value=calendar), capabilities=AsyncMock(return_value={
        'expires_at': utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))}), snapshot=AsyncMock())
    repo = N(exposure=N(evaluate_requirements=AsyncMock()), prepare=AsyncMock())
    orders = N(claim_writer=AsyncMock())
    guardian = OptionGuardian(repo, new_entry_enabled=enabled, orders=orders,
        account=N(snapshot=AsyncMock(return_value=dump)), market=market)
    guardian.admission_activation = N(check_entry_phase=AsyncMock())
    return N(guardian=guardian, repository=repo, policies=N(policy=AsyncMock(return_value=dump)))


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [False, True])
async def test_preparation_reaches_evidence_without_entry_gate(enabled):
    s = service(enabled)
    caps = {'expires_at': utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))}
    metrics = N(model_dump=lambda **_: {})
    # Isolate orchestration: full evidence validation is covered by SDK tests.
    # Reaching validation proves neither the initial nor final entry gate vetoed it.
    with patch('src.risk_service.plan_preparation.dataclass_to_payload', return_value=caps), \
         patch('src.risk_service.plan_preparation.assess_preparation', return_value=metrics), \
         patch('src.risk_service.plan_preparation.PlanPreparationEvidence.model_validate', side_effect=RuntimeError('evidence reached')):
        with pytest.raises(RuntimeError, match='evidence reached'):
            await review_preparation(s, request())
    s.guardian.admission_activation.check_entry_phase.assert_not_awaited()
    s.repository.exposure.evaluate_requirements.assert_awaited_once()
    s.guardian.market.snapshot.assert_not_awaited()
    s.guardian.orders.claim_writer.assert_not_awaited()
    s.repository.prepare.assert_not_awaited()
    assert s.guardian.new_entry_enabled is enabled


@pytest.mark.asyncio
async def test_entry_request_is_rejected_before_external_reads():
    s = service(False)
    result = await review_preparation(s, request().model_copy(update={'assessment_phase': 'ENTRY'}))
    assert not result.prepared and result.reasons == ['PLAN_PREPARATION_SCOPE_INVALID']
    assert not result.execution_authority
    s.policies.policy.assert_not_awaited()
    s.guardian.account.snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_guardian_preparation_remains_blocked_without_writes():
    s = service(False)
    with pytest.raises(OptionDomainError, match='OPTIONS_NEW_ENTRY_DISABLED'):
        await s.guardian.prepare(object(), object(), orders_checkpoint='unused')
    s.guardian.orders.claim_writer.assert_not_awaited()
    s.repository.prepare.assert_not_awaited()
    assert s.guardian.new_entry_enabled is False


@pytest.mark.asyncio
async def test_policy_rejection_is_preserved_without_entry_permission():
    s = service(False)
    s.policies.policy.side_effect = OptionDomainError('EXPOSURE_POLICY_UNAVAILABLE', 'fixture')
    result = await review_preparation(s, request())
    assert result.reasons == ['EXPOSURE_POLICY_UNAVAILABLE']
    assert not result.prepared and not result.execution_authority
    s.guardian.orders.claim_writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_replacement_is_rejected_before_external_reads():
    from ati_shared_sdk.common.options.reprice import OptionEntryReplacementTerms
    s = service(False)
    replacement = OptionEntryReplacementTerms(previous_group_id='prior', reconciliation_hash='a' * 64,
        remaining_groups=1, signed_limit='1', conservative_price='1', opening_attempts=1)
    result = await review_preparation(s, request().model_copy(update={'replacement': replacement}))
    assert not result.prepared and result.reasons == ['PLAN_PREPARATION_SCOPE_INVALID']
    assert not result.execution_authority
    s.policies.policy.assert_not_awaited()
    s.guardian.account.snapshot.assert_not_awaited()
