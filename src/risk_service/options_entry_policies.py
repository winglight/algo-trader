"""Risk-owned, versioned coverage rules derive exact plan funding/fee bounds."""

from datetime import date, datetime, timezone
from decimal import localcontext
from typing import Literal

from pydantic import Field, field_validator, model_validator, model_serializer

from ati_shared_sdk.common.options.symbols import UnderlyingSymbol
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier, account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.semantics import SUPPORTED_STRUCTURES, execution_structure_limits, structure_family

from .exposure_repository import AccountScope


class OptionEntryPolicyRule(EvidenceModel):
    funding_model: Literal['GROSS_DELIVERY','ALPACA_NATIVE_MLEG'] = 'GROSS_DELIVERY'
    account: AccountScope
    policy_id: Identifier
    revision: int = Field(ge=1, le=2**53 - 1)
    source_ref: Identifier
    certification: Literal["PAPER_CERTIFIED", "LIVE_CERTIFIED"] | None = None
    underlying: UnderlyingSymbol
    structure: str
    expiry_from: str
    expiry_through: str
    strike_min: str
    strike_max: str
    max_groups: int = Field(ge=1, le=2**53 - 1)
    max_attempts: int = Field(ge=1, le=100)
    max_abs_entry_price: str
    required_cash_per_group: str
    required_buying_power_per_group: str
    incremental_risk_cash_per_group: str
    assignment_cash_per_group: str
    opening_fee_fixed_cash: str
    opening_fee_per_contract: str
    closing_fee_fixed_cash: str
    closing_fee_per_contract: str
    as_of: str
    expires_at: str

    @model_serializer(mode='wrap')
    def preserve_original_rules(self,handler):
        result=handler(self)
        if self.funding_model=='GROSS_DELIVERY':result.pop('funding_model',None)
        return result

    @field_validator("strike_min", "strike_max", "max_abs_entry_price", "required_cash_per_group",
        "required_buying_power_per_group", "incremental_risk_cash_per_group", "assignment_cash_per_group",
        "opening_fee_fixed_cash", "opening_fee_per_contract", "closing_fee_fixed_cash", "closing_fee_per_contract")
    @classmethod
    def cash(cls, value):
        require(decimal_value(value) >= 0, "EXPOSURE_POLICY_INVALID", "Policy bounds cannot be negative.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def coverage(self):
        require(self.funding_model!='ALPACA_NATIVE_MLEG' or
            self.account.broker=='ALPACA' and self.account.environment=='PAPER'
            and self.structure in {'CALL_DEBIT_VERTICAL','PUT_DEBIT_VERTICAL','CALL_CREDIT_VERTICAL','PUT_CREDIT_VERTICAL','CALL_BUTTERFLY','IRON_CONDOR','IRON_BUTTERFLY'},
            'EXPOSURE_POLICY_INVALID','Native MLeg funding is an explicitly scoped Alpaca PAPER hedged-structure policy.')
        require(self.structure in SUPPORTED_STRUCTURES, "EXPOSURE_POLICY_INVALID", "Policy needs a supported structure.")
        require(date.fromisoformat(self.expiry_from).isoformat() == self.expiry_from
                and date.fromisoformat(self.expiry_through).isoformat() == self.expiry_through
                and self.expiry_from <= self.expiry_through,
                "EXPOSURE_POLICY_INVALID", "Policy expiry coverage must be explicit and ordered.")
        require(0 < decimal_value(self.strike_min) <= decimal_value(self.strike_max)
                and decimal_value(self.max_abs_entry_price) > 0
                and utc_datetime(self.as_of) < utc_datetime(self.expires_at),
                "EXPOSURE_POLICY_INVALID", "Policy needs bounded strike, price and validity ranges.")
        return self

    def covers(self, request, family):
        spec, target = request.spec, request.context
        max_legs, max_ratio = execution_structure_limits(self.structure)
        price = decimal_value(request.replacement.conservative_price if request.replacement else spec.order_policy.entry_signed_limit)
        return (self.account.key == account_key(target) and self.structure == family and len(spec.legs) == max_legs
            and spec.groups <= self.max_groups and spec.order_policy.max_attempts <= self.max_attempts
            and abs(price) <= decimal_value(self.max_abs_entry_price)
            and all(leg.contract.underlying == self.underlying and leg.contract.currency == "USD"
                and leg.contract.multiplier == 100 and leg.contract.deliverable_id == "STANDARD_100_SHARES"
                and leg.contract.exercise_style == "AMERICAN" and leg.contract.settlement == "PHYSICAL"
                and self.expiry_from <= leg.contract.expiry <= self.expiry_through
                and decimal_value(self.strike_min) <= decimal_value(leg.contract.strike) <= decimal_value(self.strike_max)
                and 0 < abs(leg.ratio) <= max_ratio for leg in spec.legs))

    def estimate(self, request):
        # Funding covers the entire round, including a remaining-group reprice.
        # Existing assessment adds repeat-opening fees and expiry-loss floors.
        with localcontext() as context:
            context.prec = 160
            groups = request.spec.groups
            contracts = groups * sum(abs(leg.ratio) for leg in request.spec.legs)
            amounts = {name: decimal_string(decimal_value(getattr(self, source)) * groups) for name, source in (
                ("required_cash_bound", "required_cash_per_group"),
                ("required_buying_power_bound", "required_buying_power_per_group"),
                ("incremental_risk_cash_bound", "incremental_risk_cash_per_group"),
                ("assignment_cash_requirement", "assignment_cash_per_group"))}
            for side in ("opening", "closing"):
                amounts[side + "_fee_cash"] = decimal_string(decimal_value(getattr(self, side + "_fee_fixed_cash"))
                    + decimal_value(getattr(self, side + "_fee_per_contract")) * contracts)
            if self.funding_model=='ALPACA_NATIVE_MLEG':
                from ati_shared_sdk.common.options.economics import expiry_risk
                legs=request.spec.legs
                require(len({(leg.contract.underlying,leg.contract.expiry,leg.contract.multiplier) for leg in legs})==1,
                    'EXPOSURE_ESTIMATE_UNAVAILABLE','MLeg offsets require the same underlying, expiry and multiplier.')
                intrinsic=expiry_risk(legs,entry_signed_price='0',groups=groups,total_fee_bound_cash='0')
                require(not intrinsic.unbounded and intrinsic.max_loss_cash is not None,
                    'UNBOUNDED_RISK','Native MLeg funding cannot cover an unhedged payoff.')
                price=decimal_value(request.spec.order_policy.entry_signed_limit)+decimal_value(request.spec.order_policy.max_adverse_slippage)
                premium=max(decimal_value('0'),price*groups*legs[0].contract.multiplier)
                fees=decimal_value(amounts['opening_fee_cash'])*request.spec.order_policy.max_attempts+decimal_value(amounts['closing_fee_cash'])
                # Alpaca documents maintenance on worst intrinsic payoff,
                # ignoring credit premiums. Add debit and both fee bounds.
                funded=decimal_string(intrinsic.max_loss_cash+premium+fees)
                amounts.update(required_cash_bound=funded,required_buying_power_bound=funded,assignment_cash_requirement='0')
        return OptionEntryPolicyEvidence(context=request.context,
            plan_hash=content_hash("OptionExecutionSpec", request.spec.model_dump(mode="json")),
            policy_id=self.policy_id, revision=self.revision, source_ref="policy_" + digest(self.model_dump(mode="json")),
            method="CERTIFIED_CONSERVATIVE", certification=self.certification,
            as_of=self.as_of, expires_at=self.expires_at, **amounts)


class OptionEntryPolicies:
    """Exact funding/fee bounds and reusable rules with explicit coverage."""

    def __init__(self, policies=(), *, rules=(), fallback=None):
        self.fallback = fallback
        self.policies = {}
        require(len(policies) + len(rules) <= 1000, "EXPOSURE_POLICY_INVALID", "Policy registry is bounded.")
        for value in policies:
            policy = OptionEntryPolicyEvidence.model_validate(value)
            key = (account_key(policy.context), policy.plan_hash)
            require(key not in self.policies, "EXPOSURE_POLICY_INVALID", "An exact account/plan has one current policy.")
            self.policies[key] = policy
        self.rules = tuple(OptionEntryPolicyRule.model_validate(value) for value in rules)
        keys = [(rule.account.key, rule.policy_id) for rule in self.rules]
        require(len(set(keys)) == len(keys), "EXPOSURE_POLICY_INVALID", "Only one current revision of each policy may be configured.")
        self.initialized = not self.rules

    @classmethod
    def from_json(cls, raw, rules_raw=None):
        values, rules = (strict_json_loads(value) if value else [] for value in (raw, rules_raw))
        require(type(values) is list and type(rules) is list, "EXPOSURE_POLICY_INVALID", "Server policy configuration must be lists.")
        return cls(values, rules=rules)

    async def initialize(self, sessions):
        """Retain immutable definitions at startup; entry evaluation stays read-only."""
        if not self.rules:
            return
        async with sessions() as session:
            for rule in self.rules:
                body = rule.model_dump(mode="json")
                params = dict(key=rule.account.key, id=rule.policy_id, revision=rule.revision,
                    hash=digest(body), payload=canonical_bytes(body).decode())
                await session.execute("""INSERT INTO option_entry_policy_definition
                    (account_key,policy_id,revision,definition_hash,definition)
                    VALUES (:key,:id,:revision,:hash,:payload)
                    ON DUPLICATE KEY UPDATE definition_hash=definition_hash""", params)
                row = (await session.execute("""SELECT definition_hash,definition FROM option_entry_policy_definition
                    WHERE account_key=:key AND policy_id=:id AND revision=:revision""", params)).mappings().first()
                require(row is not None and row["definition_hash"] == params["hash"]
                        and strict_json_loads(row["definition"]) == body,
                        "EXPOSURE_POLICY_CONFLICT", "A saved policy revision cannot change its definition.")
        self.initialized = True

    def _native_broker_source(self, request):
        return (self.fallback is not None and request.context.broker == 'IBKR'
                and request.context.environment == 'PAPER' and request.model_policy is None)

    async def policy(self, request):
        if self._native_broker_source(request):
            # User monetary limits remain independent Account/Risk checks.
            # Local funding/fee tables cannot replace the current broker source.
            return await self.fallback.policy(request)
        result = self.policies.get((account_key(request.context), content_hash("OptionExecutionSpec", request.spec.model_dump(mode="json"))))
        if result is not None:
            return result
        require(self.initialized, "EXPOSURE_POLICY_UNAVAILABLE", "Policy definitions have not been retained.")
        family = structure_family([leg.model_dump(mode="json") for leg in request.spec.legs])
        now = datetime.now(timezone.utc)
        matches = [rule for rule in self.rules if utc_datetime(rule.as_of) <= now < utc_datetime(rule.expires_at)
                   and rule.covers(request, family)]
        if (not matches and self.fallback is not None
                and not self._has_account_configuration(request)):
            # A missing per-plan registry is not a missing user monetary limit.
            # Explicit (including expired) configured coverage never silently
            # falls back to a different source or revives revoked evidence.
            return await self.fallback.policy(request)
        require(len(matches) == 1, "EXPOSURE_POLICY_UNAVAILABLE", "Exactly one current policy must cover this plan.")
        return matches[0].estimate(request)

    def _has_account_configuration(self, request):
        key = account_key(request.context)
        return (any(account == key for account, _ in self.policies)
                or any(rule.account.key == key for rule in self.rules))

    async def validate_current(self, request, retained):
        if retained.method == 'NATIVE_OPEN_BROKER_OBSERVED':
            require(self._native_broker_source(request), 'BROKER_PREVIEW_UNAVAILABLE',
                'The current native broker cost source is no longer configured.')
            await self.fallback.validate_current(request, retained)
            return
        native_fallback = retained.method == 'BROKER_WHAT_IF' and retained.source_ref.startswith(('native-entry-', 'native-review-'))
        if retained.method not in {'PAPER_MODEL_ESTIMATE', 'NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'} and not native_fallback:
            require(await self.policy(request) == retained, 'EXPOSURE_POLICY_CHANGED',
                'The prepared policy was changed or withdrawn.')
            return
        require(self.fallback is not None and self.initialized, 'EXPOSURE_POLICY_UNAVAILABLE',
            'The retained PAPER funding model is no longer available.')
        require(not self._has_account_configuration(request),
            'EXPOSURE_POLICY_CHANGED', 'Explicit current policy supersedes the retained PAPER model.')
        await self.fallback.validate_current(request, retained)


    async def aclose(self):
        close = getattr(self.fallback, 'aclose', None)
        if close is not None:
            await close()
