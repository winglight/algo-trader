"""Admission from persisted user amounts and independent flat-account evidence.

This is not an estimator certification or an environment-policy fallback. It
only derives a zero *existing* exposure baseline from proven empty inventory.
Non-flat inventory needs a separate trustworthy baseline valuation provider.
"""
from datetime import timezone
from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionReceipt, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from .exposure_repository import AccountScope

SOURCE = 'ACCOUNT_USER_SETTINGS'


class SettingsAdmissionPolicy(EvidenceModel):
    source_kind: Literal['ACCOUNT_USER_SETTINGS'] = SOURCE
    baseline_source: Literal['INDEPENDENT_FLAT_ACCOUNT'] = 'INDEPENDENT_FLAT_ACCOUNT'
    account: AccountScope
    policy_id: Literal['account-user-settings'] = 'account-user-settings'
    revision: int = Field(ge=1)
    source_ref: Identifier
    settings_hash: Hash
    updated_by: Identifier
    max_open_risk_cash: str
    bp_limit_cash: str
    baseline_open_risk_cash: Literal['0'] = '0'

    @field_validator('max_open_risk_cash', 'bp_limit_cash')
    @classmethod
    def amounts(cls, value):
        require(decimal_value(value) >= 0, 'ACCOUNT_LIMIT_INVALID', 'User amounts must be nonnegative.')
        return decimal_string(decimal_value(value))


def is_settings_policy(policy):
    return isinstance(policy, dict) and policy.get('source_kind') == SOURCE


async def settings_for(repo, target):
    scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
    async with repo.sessions() as session:
        return await repo._row(session, 'SELECT * FROM account_exposure_limits WHERE account_key=:key', {'key':scope.key})


def policy_for(settings, scope):
    amounts = dict(max_open_risk_cash=decimal_string(Decimal(str(settings['max_open_risk_cash']))),
                   bp_limit_cash=decimal_string(Decimal(str(settings['bp_limit_cash']))))
    identity = dict(account=scope.model_dump(mode='json'), revision=settings['resource_version'],
                    updated_by=settings['updated_by'], **amounts)
    settings_hash = digest(identity)
    return SettingsAdmissionPolicy(**identity, settings_hash=settings_hash, source_ref='account-settings-'+settings_hash)


def require_stock_baseline(account, now):
    """Inventory alone cannot value an external holding; unknown is never zero."""
    stocks = account.observation.stock_inventory
    require(stocks is not None and stocks.complete and not stocks.reason_codes,
        'BASELINE_RISK_EVIDENCE_UNAVAILABLE', 'Independent complete stock inventory is required to establish existing exposure.')
    require(0 <= (now - utc_datetime(stocks.as_of)).total_seconds() <= 5,
        'BASELINE_RISK_EVIDENCE_STALE', 'Existing stock inventory evidence must be current.')
    require(not any(decimal_value(item.signed_quantity) != 0 for item in stocks.positions), 'BASELINE_RISK_EVIDENCE_UNAVAILABLE',
        'Existing stock holdings require independent baseline risk valuation; user limits are already saved.')


def require_flat_baseline(account, now):
    account.require_fresh(now)
    observation = account.observation
    require(account.complete and not any(item.signed_contracts != 0 for item in observation.positions) and not observation.unresolved_positions
        and not observation.open_order_refs and not observation.unowned_order_refs
        and not any(item.signed_remaining_contracts != 0 for item in account.ownership.lots),
        'BASELINE_RISK_EVIDENCE_UNAVAILABLE', 'Existing exposure requires an independent baseline risk valuation.')
    require_stock_baseline(account, now)


def ready(budget, proof, now):
    """Retain proof identity, but consume latest user amounts without reactivation."""
    policy = SettingsAdmissionPolicy.model_validate(proof['policy'])
    scope = AccountScope(broker=budget['broker'], environment=budget['environment'], account_id=budget['account_id'])
    require(policy.account == scope, 'ADMISSION_EVIDENCE_INVALID', 'Settings authority belongs to another account.')
    settings = budget.get('_limits')
    require(settings is not None, 'ACCOUNT_RISK_SETTINGS_REQUIRED', 'Account user limits must remain configured.')
    require(settings['resource_version'] >= policy.revision, 'ADMISSION_EVIDENCE_INVALID', 'User settings version cannot move backwards.')
    expected = policy_for(dict(max_open_risk_cash=policy.max_open_risk_cash,bp_limit_cash=policy.bp_limit_cash,
        resource_version=policy.revision,updated_by=policy.updated_by), scope)
    require(expected == policy, 'ADMISSION_EVIDENCE_INVALID', 'Retained settings provenance changed.')
    original = AccountEvidenceSnapshot.model_validate(proof['account'])
    target = original.observation.execution_target
    authorized_at = utc_datetime(proof['authorized_at'])
    from .exposure_activation import AccountAdmissionActivation
    AccountAdmissionActivation._check(target,
        OrdersAdmissionEvidence.model_validate(proof['orders']),
        RunnerAdmissionFence.model_validate(proof['runner']), original, authorized_at,
        enforced_before=RunnerAdmissionFence.model_validate(proof['runner_enforced_before']))
    require_flat_baseline(original, authorized_at)
    require((target.broker,target.environment,target.account_id,target.profile_id,target.expected_generation) ==
        (scope.broker,scope.environment,scope.account_id,budget['profile_id'],budget['generation']),
        'EXECUTION_TARGET_CHANGED', 'Settings admission proof belongs to another connection.')
    wire = strict_json_loads(budget.get('account_evidence') or '{}')
    require(digest(wire) == budget.get('account_evidence_hash'), 'ACCOUNT_EVIDENCE_UNAVAILABLE',
        'Settings admission requires independent current Account evidence.')
    account = AccountEvidenceSnapshot.model_validate(wire)
    require(account.observation.execution_target == target, 'EXECUTION_TARGET_CHANGED', 'Current Account evidence changed context.')
    require_stock_baseline(account, now.replace(tzinfo=timezone.utc))


async def activate(activation, request, settings):
    repo, target = activation.exposure.repository, request.context
    scope = activation.exposure.scope(target)
    policy = policy_for(settings, scope)
    orders, fence, account, enforced_before = await activation._collect(target)
    proof = dict(policy=policy.model_dump(mode='json'), authorized_at=utc_string(repo.clock()), orders=orders.model_dump(mode='json'),
        runner=fence.model_dump(mode='json'), runner_enforced_before=enforced_before.model_dump(mode='json'),
        account=account.model_dump(mode='json'))
    body = request.model_dump(mode='json')
    async def execute(bound):
        activation._check(target, orders, fence, account, bound.clock(), enforced_before=enforced_before)
        async with bound.sessions() as session:
            current = await bound._lock(session, scope.key)
            require(current.get('_limits') is not None and policy_for(current['_limits'],scope) == policy,
                'VERSION_CONFLICT', 'User settings changed during activation; retry with the latest configuration.')
            require(not current['global_halt'] and not current.get('option_recovery_required',False),
                'ACCOUNT_RECOVERY_REQUIRED', 'Activation cannot clear halt or unresolved recovery.')
            require(current['generation'] <= target.expected_generation,
                'EXECUTION_TARGET_CHANGED', 'Activation cannot move the connection backwards.')
            retained = strict_json_loads(current['admission_evidence']) if current.get('admission_evidence') else None
            if retained is not None:
                require(digest(retained)==current['admission_evidence_hash'],
                    'ADMISSION_EVIDENCE_INVALID', 'Retained admission evidence changed.')
                require(not retained['policy'].get('paper_phase'), 'ADMISSION_POLICY_CONFLICT',
                    'User settings cannot clear an explicitly authorized execution phase, even while admission is disabled.')
            if current['options_enabled']:
                require(retained is not None and current['profile_id']==target.profile_id,
                    'ADMISSION_POLICY_CONFLICT', 'Active admission requires the same profile and intact retained evidence.')
            reusable = (current['options_enabled'] and retained is not None
                and is_settings_policy(retained['policy'])
                and (current['profile_id'],current['generation']) == (target.profile_id,target.expected_generation))
            if reusable:
                receipt_policy = SettingsAdmissionPolicy.model_validate(retained['policy'])
                evidence_hash = current['admission_evidence_hash']
            else:
                require_flat_baseline(account, bound.clock())
                receipt_policy = policy
                claims = await bound._row(session, """SELECT COUNT(*) AS n FROM account_exposure_claims
                    WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')""", {'key':scope.key})
                require(claims['n']==0, 'ACTIVE_EXPOSURE_REQUIRES_ADMISSION',
                    'Settings-backed activation cannot reset outstanding exposure claims.')
                evidence_hash = digest(proof)
                await session.execute("""UPDATE account_exposure_budget SET profile_id=:profile,generation=:generation,
                    open_risk_cash=:baseline,max_open_risk_cash=:maximum,bp_limit_cash=:bp,
                    options_enabled=TRUE,all_order_writers_admission_version=1,
                    admission_evidence=:proof,admission_evidence_hash=:hash WHERE account_key=:key""",
                    dict(key=scope.key,profile=target.profile_id,generation=target.expected_generation,
                        baseline=policy.baseline_open_risk_cash,maximum=policy.max_open_risk_cash,bp=policy.bp_limit_cash,
                        proof=canonical_bytes(proof).decode(),hash=evidence_hash))
            await bound.refresh_account(account)
            budget = await bound._lock(session,scope.key)
            bound._ready(budget,bound._now())
            receipt = AccountAdmissionReceipt(context=target,command_id=request.command_id,request_hash=digest(body),
                policy_id=receipt_policy.policy_id,policy_revision=receipt_policy.revision,evidence_hash=evidence_hash,
                account_checkpoint=account.checkpoint,budget_revision=budget['revision'],options_enabled=True,
                all_order_writers_admission_version=1,activated_at=utc_string(bound.clock()))
            await bound._event(session,scope.key,request.command_id,'ACCOUNT_ADMISSION_ACTIVATED',receipt.model_dump(mode='json'))
            return receipt.model_dump(mode='json')
    return AccountAdmissionReceipt.model_validate(await repo.public_command(scope,request.command_id,'ACTIVATE',body,execute))
