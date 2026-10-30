"""Configured cash fee policies and authenticated Runner qualification."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import Field

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.cash_exposure import CashAdmissionPolicy, CashFeeBound, CashQualificationRequest
from ati_shared_sdk.common.options.errors import require

from .exposure_dispatch import LegacyExposureAdmission, _wire
from .exposure_planner import CashExposurePlanner


def configured_cash_policy_json(env):
    """Install guarded writers for options without granting stock coverage."""
    raw = env.get('ORDERS_CASH_ADMISSION_POLICIES')
    if raw is None and str(env.get('ORDERS_OPTIONS_DISPATCH_ENABLED', '')).strip().lower() in {'1', 'true', 'yes', 'on'}:
        # Keep option-owned cash/delivery recovery wired without inventing fees.
        # Ordinary stock/future routing does not consult these policies.
        return '[]'
    return raw


class CashPolicyRule(EvidenceModel):
    """Operator-owned coverage, bound to stable account and native instrument."""
    broker: Identifier
    environment: Literal["PAPER", "LIVE"]
    account_id: Identifier
    symbol: Identifier
    policy_id: Identifier
    revision: int = Field(ge=1, le=2**53 - 1)
    fees: CashFeeBound


class ConfiguredCashPolicies:
    def __init__(self, raw, runner):
        values = strict_json_loads(raw)
        require(isinstance(values, list) and len(values) <= 1000,
                "EXPOSURE_POLICY_UNAVAILABLE", "Configured cash admission requires explicit bounded policies.")
        self.rules = tuple(CashPolicyRule.model_validate(value) for value in values)
        keys = [(rule.broker, rule.environment, rule.account_id, rule.symbol) for rule in self.rules]
        require(len(set(keys)) == len(keys), "EXPOSURE_POLICY_UNAVAILABLE", "Configure one current cash policy per account and symbol.")
        self.runner = runner

    async def resolve(self, order, submission):
        target = await self.runner.current_option_context()
        require(submission.account in {None, "", target.account_id}, "EXECUTION_TARGET_CHANGED", "Order account differs from the established context.")
        require(submission.sec_type == "STK", "EXPOSURE_ESTIMATE_UNAVAILABLE", "Configured cash policies cover stocks only.")
        matches = [rule for rule in self.rules if (rule.broker, rule.environment, rule.account_id, rule.symbol) ==
                   (target.broker, target.environment, target.account_id, submission.symbol)]
        require(len(matches) == 1, "EXPOSURE_POLICY_UNAVAILABLE", "No cash policy covers this account and instrument.")
        rule = matches[0]
        from algo_trader_broker_sdk.options import OptionScope
        from ati_shared_sdk.common.options.account_evidence import account_key
        scope = OptionScope("options/1.0", account_key(target), target.profile_id,
            target.expected_generation, target.account_id, target.environment.lower())
        capabilities = await self.runner.option_capabilities(scope)
        await self.runner.guard_option_context(scope)
        expected_adapter = capabilities.adapter_id
        require(order.adapter_id == expected_adapter, "EXECUTION_TARGET_CHANGED", "Order adapter differs from the established context.")
        now = datetime.now(timezone.utc)
        require(utc_datetime(rule.fees.as_of) <= now < utc_datetime(rule.fees.expires_at),
                "EXPOSURE_POLICY_UNAVAILABLE", "Configured cash fee policy is not current.")
        return CashAdmissionPolicy(context=target, policy_id=rule.policy_id, revision=rule.revision, enabled=True,
            as_of=rule.fees.as_of, expires_at=rule.fees.expires_at, fees=rule.fees)


class RunnerCashInstruments:
    def __init__(self, runner):
        self.runner = runner

    async def qualify(self, target, submission):
        require(submission.sec_type == "STK" and submission.limit_price is not None,
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "A stock limit order is required for cash qualification.")
        return await self.runner.qualify_cash_stock(CashQualificationRequest(context=target,
            symbol=submission.symbol, exchange=submission.exchange or "SMART", currency=submission.currency,
            limit_price=str(_wire(submission.limit_price))))


class ConfiguredCashExposurePlanner(CashExposurePlanner):
    """Keep ordinary equities/futures outside the option cash-admission domain.

    Option-assignment delivery closes retain their dedicated ownership and cash
    reduction proof. Previously admitted uncertain commands also retain their
    durable fence in LegacyExposureAdmission; a routing change cannot resend them.
    """

    async def plan(self, order, submission, *, modification=False):
        raw = getattr(submission, 'raw_payload', None) or {}
        owner = str(getattr(submission, 'metrics_owner_id', None) or '')
        source = getattr(submission, 'order_source', None)
        source = getattr(source, 'value', source)
        option_owned = (source == 'options' or owner.startswith('delivery:')
                        or bool(raw.get('delivery_request_ref')))
        if submission.sec_type in {'STK', 'FUT'} and not option_owned:
            # No symbol, quantity, selected-option-account or option-fee policy
            # lookup belongs here. Normal strategy Risk/EE and native broker
            # checks own all ordinary equities/futures.
            return None
        return await super().plan(order, submission, modification=modification)


def build_cash_admission(repository, *, policies_json, runner, guard, account, risk, position_limits=None):
    require(all(value is not None for value in (runner, guard, account, risk)),
            "EXPOSURE_POLICY_UNAVAILABLE", "Configured admission requires Runner, Account and Risk service clients.")
    planner = ConfiguredCashExposurePlanner(repository, policies=ConfiguredCashPolicies(policies_json, runner),
        instruments=RunnerCashInstruments(runner), account=account)
    planner.position_limits = position_limits
    return LegacyExposureAdmission(repository, planner=planner, risk=risk, guard=guard)
