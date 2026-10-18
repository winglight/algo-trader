"""Frozen Local model terms; source data and execution approval remain Risk-owned."""
from pydantic import model_serializer, model_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy, MODEL_ENTRY_VERSION
from ati_shared_sdk.common.options.models import OptionExecutionSpec


def check_policy(spec, policy):
    require((spec.algorithm_versions.entry==MODEL_ENTRY_VERSION)==(policy is not None),
        'MODEL_POLICY_REQUIRED','Model plans require their frozen companion policy.')
    if policy is not None:
        policy.check_spec(spec)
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


def policy_from_plan(saved, plan):
    from .repository import checked
    from .plan_snapshot import PlanReferenceSnapshot
    policy=None
    require((saved['reference_snapshot'] is None)==(saved['reference_snapshot_hash'] is None),
        'PLAN_REFERENCE_CHANGED','Frozen plan metadata retention is incomplete.')
    if saved['reference_snapshot'] is not None:
        metadata=PlanReferenceSnapshot.model_validate(checked(saved['reference_snapshot'],saved['reference_snapshot_hash'])).check(plan.model_dump(mode='json'))
        policy=metadata.model_policy
    return check_policy(plan.spec,policy)
