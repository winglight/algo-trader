"""Entry adopts valid configured policy revisions without legacy reconciliation."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from src.risk_service.exposure_repository import AccountScope
from src.risk_service.options_entry_service import OptionEntryService


def admission():
    now = datetime(2026, 10, 26, 13, 30, tzinfo=timezone.utc)
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='paper',
        profile_id='profile', expected_generation=3)
    scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
    raw = dict(account=scope.model_dump(), policy_id='authorized-paper', revision=2,
        source_ref='explicit-test-authorization', baseline_open_risk_cash='0',
        max_open_risk_cash='2000', bp_limit_cash='90000',
        as_of=utc_string(now-timedelta(minutes=1)), expires_at=utc_string(now+timedelta(hours=1)))
    policies = AccountAdmissionPolicies(json.dumps([raw]))
    @asynccontextmanager
    async def sessions():
        yield object()
    repo = N(sessions=sessions, _row=AsyncMock(), clock=lambda: now)
    activation = AccountAdmissionActivation(N(repository=repo, scope=lambda _: scope), policies=policies)
    activation.activate = AsyncMock()
    definition = policies.rules[0].model_dump(mode='json')
    evidence = dict(policy=definition)
    repo._row.return_value = dict(profile_id='profile', generation=3, options_enabled=True,
        admission_evidence=json.dumps(evidence), admission_evidence_hash=digest(evidence))
    # Settings are independently stored, not another projection of the budget.
    async def row(session, sql, params):
        return None if 'account_exposure_limits' in sql else repo._row.return_value
    repo._row.side_effect = row
    return activation, repo, target, definition


@pytest.mark.parametrize('state,activates', [
    ('missing', True), ('disabled', True), ('generation', True), ('policy', True), ('current', False),
])
def test_current_context_and_policy_are_checked_without_legacy_reconciliation(state, activates):
    async def scenario():
        activation, repo, target, definition = admission()
        budget = repo._row.return_value
        if state == 'missing':
            repo._row.return_value = None
        elif state == 'disabled':
            budget['options_enabled'] = False
        elif state == 'generation':
            budget['generation'] = 2
        elif state == 'policy':
            evidence = dict(policy={**definition, 'revision': 1,
                'expires_at': utc_string(repo.clock()-timedelta(minutes=1))})
            budget.update(admission_evidence=json.dumps(evidence), admission_evidence_hash=digest(evidence))
        await activation.ensure_current(target)
        assert activation.activate.await_count == int(activates)
        if activates:
            command = activation.activate.await_args.args[0]
            assert command.context == target
            assert command.command_id == 'option-account-' + digest([target.model_dump(mode='json'), definition])
    asyncio.run(scenario())


def test_same_connection_policy_revision_has_a_new_stable_activation_key():
    async def scenario():
        activation, repo, target, definition = admission()
        repo._row.return_value = None
        await activation.ensure_current(target)
        first = activation.activate.await_args.args[0].command_id
        await activation.ensure_current(target)
        assert activation.activate.await_args.args[0].command_id == first
        activation.policies = AccountAdmissionPolicies(json.dumps([{**definition, 'revision': 3}]))
        await activation.ensure_current(target)
        assert activation.activate.await_args.args[0].command_id != first
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['expired_config', 'tampered_retained'])
def test_policy_recovery_never_extends_expired_configuration_or_accepts_tampering(failure):
    async def scenario():
        activation, repo, target, definition = admission()
        if failure == 'expired_config':
            activation.policies = AccountAdmissionPolicies(json.dumps([{**definition,
                'as_of': utc_string(repo.clock()-timedelta(hours=2)),
                'expires_at': utc_string(repo.clock()-timedelta(hours=1))}]))
            code = 'ACCOUNT_RISK_SETTINGS_REQUIRED'
        else:
            repo._row.return_value['admission_evidence_hash'] = '0'*64
            code = 'ADMISSION_EVIDENCE_INVALID'
        with pytest.raises(OptionDomainError, match=code):
            await activation.ensure_current(target)
        activation.activate.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize('refused', [False, True])
def test_entry_checks_current_admission_before_collecting_trade_inputs(refused):
    async def scenario():
        target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='paper',
            profile_id='profile', expected_generation=3)
        activation = N(ensure_current=AsyncMock(side_effect=OptionDomainError(
            'ADMISSION_POLICY_UNAVAILABLE', 'Policy expired.') if refused else None), check_entry_phase=AsyncMock())
        guardian = N(repository=object(), admission_activation=activation,
            require_new_entry=Mock(), account=None, market=None)
        service = OptionEntryService(guardian, policies=object())
        request = N(context=target, spec=object())
        with pytest.raises(OptionDomainError, match='ADMISSION_POLICY_UNAVAILABLE' if refused else 'ENTRY_INPUTS_UNAVAILABLE'):
            await service.evidence(request)
        activation.ensure_current.assert_awaited_once_with(target)
        assert activation.check_entry_phase.await_count == int(not refused)
    asyncio.run(scenario())

