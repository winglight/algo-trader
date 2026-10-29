"""Frozen Local model terms; source data and execution approval remain Risk-owned."""
from pydantic import model_serializer, model_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy, MODEL_ENTRY_VERSION
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.canonical import decimal_value
from ati_shared_sdk.common.options.contract import content_hash


def check_policy(spec, policy):
    require((spec.algorithm_versions.entry==MODEL_ENTRY_VERSION)==(policy is not None),
        'MODEL_POLICY_REQUIRED','Model plans require their frozen companion policy.')
    if policy is not None:
        if isinstance(spec, OptionExecutionSpec):
            policy.check_spec(spec)
        else:
            from .plan_binding import plan_hash
            require(policy.spec_hash == plan_hash(spec)
                and policy.template_pin in spec.template_pins
                and decimal_value(spec.order_policy.max_adverse_slippage) == 0,
                'MODEL_POLICY_CHANGED','Model terms must bind the exact economic plan.')
        require(spec.plan_profile!='T06' or policy.kind=='T06','MODEL_POLICY_CHANGED','T06 requires its exact stress terms.')
        require(spec.plan_profile!='T04' or policy.kind=='T03','MODEL_POLICY_CHANGED','T04 requires its frozen threshold model cap.')
    return policy


class ModelPlanInput(EvidenceModel):
    spec: OptionExecutionSpec
    model_policy: OptionModelEntryPolicy | None = None

    @model_serializer(mode='wrap')
    def retain_quote_wire(self, handler):
        wire=handler(self)
        if self.model_policy is None:
            wire.pop('model_policy',None)
        return wire

    @model_validator(mode='after')
    def frozen(self):
        check_policy(self.spec,self.model_policy)
        return self


def policy_from_plan(saved, plan, *, execution_spec=None):
    from .repository import checked
    from .plan_snapshot import PlanReferenceSnapshot
    policy=None
    require((saved['reference_snapshot'] is None)==(saved['reference_snapshot_hash'] is None),
        'PLAN_REFERENCE_CHANGED','Frozen plan metadata retention is incomplete.')
    if saved['reference_snapshot'] is not None:
        from .plan_snapshot import project_references
        original=checked(saved['payload'],saved['payload_hash'])
        metadata=PlanReferenceSnapshot.model_validate(project_references(
            checked(saved['reference_snapshot'],saved['reference_snapshot_hash']),original,plan.model_dump(mode='json')))
        policy=metadata.model_policy
    check_policy(plan.spec,policy)
    if execution_spec is not None and policy is not None:
        # Only the concrete round receives a hash over its account/bindings.
        policy=OptionModelEntryPolicy.model_validate({**policy.model_dump(mode='json'),
            'spec_hash':content_hash('OptionExecutionSpec',execution_spec.model_dump(mode='json'))})
        return check_policy(execution_spec,policy)
    return policy
