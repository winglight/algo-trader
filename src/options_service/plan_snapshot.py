"""Immutable plan metadata, including separately pinned model terms."""
from typing import Literal

from pydantic import Field, field_validator, model_serializer

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from .algorithm_selection import AlgorithmChoice


def _reference_hash(spec):
    if spec.get('protocol')=='option-execution/1.0':
        return content_hash('OptionExecutionSpec',spec)
    from .plan_binding import plan_hash
    return plan_hash(spec)


class LegReference(EvidenceModel):
    leg_id: Identifier
    selected_source: Literal["A", "B", "MANUAL"] | None
    entry_reference_price: str | None
    quote_as_of: str | None

    @field_validator("entry_reference_price")
    @classmethod
    def price(cls, value):
        if value is not None:
            require(decimal_value(value) >= 0, "PRICE_INPUT_INVALID", "Premium references cannot be negative.")
            return decimal_string(decimal_value(value))
        return value

    @field_validator("quote_as_of")
    @classmethod
    def time(cls, value):
        if value is not None:
            utc_datetime(value)
        return value


class PlanReferenceSnapshot(EvidenceModel):
    saved_preferences: dict | None = None
    algorithm_selection: AlgorithmChoice | None = None
    plan_id: Identifier
    basket_id: Identifier
    plan_version: int = Field(ge=1)
    spec_hash: Hash
    legs: list[LegReference] = Field(min_length=1, max_length=4)
    model_policy: OptionModelEntryPolicy | None = None
    preparation_review_hash: Hash | None = None
    confirmation_basis: Literal['CONDITIONAL_PLAN_PREPARATION','SAVED_CONFIGURATION'] | None = None

    @model_serializer(mode="wrap")
    def quote_metadata(self, handler):
        wire=handler(self)
        if self.saved_preferences is None:wire.pop('saved_preferences',None)
        if self.algorithm_selection is None:wire.pop('algorithm_selection',None)
        if self.model_policy is None:
            wire.pop("model_policy",None)
        if self.preparation_review_hash is None:
            wire.pop('preparation_review_hash',None)
        if self.confirmation_basis is None:
            wire.pop('confirmation_basis',None)
        return wire

    def check(self, plan):
        spec = plan["spec"]
        legacy=spec.get('protocol')=='option-execution/1.0'
        from .plan_binding import plan_spec
        expected_hash=_reference_hash(spec)
        require(self.plan_id == plan["plan_id"] and self.basket_id == plan["basket_id"]
                and self.plan_version == plan["version"]
                and self.spec_hash == expected_hash
                and [leg.leg_id for leg in self.legs] == [leg["leg_id"] for leg in spec["legs"]],
                "PLAN_REFERENCE_CHANGED", "Display references must belong to the exact frozen plan.")
        from .model_plan import check_policy
        require((self.preparation_review_hash is not None)==(self.confirmation_basis=='CONDITIONAL_PLAN_PREPARATION'),
            'PLAN_REFERENCE_CHANGED','Conditional preparation metadata is incomplete.')
        check_policy(OptionExecutionSpec.model_validate(spec) if legacy else plan_spec(spec),self.model_policy)
        return self


def project_references(raw_snapshot, original_plan, projected_plan):
    """Validate legacy evidence before projecting its economic plan identity.

    The old execution hash is checked against the original stored payload;
    never relabel unverified account-bound evidence with a new plan hash.
    """
    snapshot=PlanReferenceSnapshot.model_validate(raw_snapshot).check(original_plan)
    from .plan_binding import plan_hash
    neutral_hash=plan_hash(projected_plan['spec'])
    result=snapshot.model_dump(mode='json')
    result['spec_hash']=neutral_hash
    if result.get('model_policy') is not None:
        result['model_policy']={**result['model_policy'],'spec_hash':neutral_hash}
    return PlanReferenceSnapshot.model_validate(result).check(projected_plan).model_dump(mode='json')


def freeze_references(plan, reviewed_spec, draft, model_policy=None, *, preparation_review_hash=None, saved_configuration=False):
    # A direct API preview can differ from the current draft. Its confirmed
    # execution spec is valid, but draft references must never be relabelled.
    matched = draft is not None and draft["spec"] == reviewed_spec
    layers = {item["leg_id"]: item for item in draft.get("price_layers", [])} if matched else {}
    inputs = {item["leg_id"]: item for item in draft.get("price_inputs", [])} if matched else {}
    legs = []
    for leg in plan["spec"]["legs"]:
        layer, source = layers.get(leg["leg_id"]), inputs.get(leg["leg_id"])
        if layer is not None:
            selected = layer["selected_source"]
            price = layer["effective_reference_price"]
            as_of = (layer.get("a") or {}).get("as_of") if selected == "A" else None
        elif source is not None:
            selected = source["selected_source"]
            ref = next((value for value in (plan['spec']['exit_policy'].get('rule') or {}).get('leg_prices', []) if value['leg_id'] == leg['leg_id']), None)
            price = ref['entry'] if ref else source["manual_price"] if selected == "MANUAL" else None
            as_of = None
        else:
            selected, price, as_of = None, None, None
        legs.append(LegReference(leg_id=leg["leg_id"], selected_source=selected,
            entry_reference_price=price, quote_as_of=as_of))
    frozen=None
    if model_policy is not None:
        policy=OptionModelEntryPolicy.model_validate(model_policy)
        from .model_plan import check_policy
        from .plan_binding import plan_spec
        reviewed=OptionExecutionSpec.model_validate(reviewed_spec) if reviewed_spec.get('protocol')=='option-execution/1.0' else plan_spec(reviewed_spec)
        check_policy(reviewed,policy)
        frozen=OptionModelEntryPolicy.model_validate({**policy.model_dump(mode="json"),"spec_hash":_reference_hash(plan['spec'])})
    return PlanReferenceSnapshot(saved_preferences={key:draft[key] for key in ('price_inputs','price_layers','adverse_buffer','total_fee_bound_cash','workspace_estimate_id','workspace_estimate_hash','price_algorithm_adoption','pricing_algorithm_selection') if key in draft} if saved_configuration and matched else None,algorithm_selection=draft.get('algorithm_selection') if matched else None,model_policy=frozen,preparation_review_hash=preparation_review_hash,
        confirmation_basis='SAVED_CONFIGURATION' if saved_configuration else 'CONDITIONAL_PLAN_PREPARATION' if preparation_review_hash else None,
        plan_id=plan["plan_id"], basket_id=plan["basket_id"], plan_version=plan["version"],
        spec_hash=_reference_hash(plan['spec']), legs=legs).check(plan).model_dump(mode="json")
