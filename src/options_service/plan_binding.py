"""Account-independent plans; native execution bindings exist only for a round."""
from copy import deepcopy

from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionPlanSpec, PlanVersion


def plan_spec(raw):
    value = raw.model_dump(mode='json') if hasattr(raw, 'model_dump') else deepcopy(raw)
    if 'spec' in value:
        value = value['spec']
    if value.get('protocol') == 'option-execution/1.0':
        # This is an explicit projection, never relabelling execution evidence.
        value.pop('execution_target', None)
        value.pop('bindings', None)
        value['protocol'] = 'option-plan/1.0'
    return OptionPlanSpec.model_validate(value)


def plan_hash(raw):
    return content_hash('OptionPlanSpec', plan_spec(raw).model_dump(mode='json'))


def read_plan_version(raw):
    value = raw.model_dump(mode='json') if hasattr(raw, 'model_dump') else deepcopy(raw)
    if value['spec'].get('protocol') == 'option-execution/1.0':
        from ati_shared_sdk.common.options.models import LegacyPlanVersion
        # Verify the retained legacy document before projecting it. Its stored
        # bytes and financial evidence are never overwritten by this read.
        LegacyPlanVersion.model_validate(value)
        value['spec'] = plan_spec(value['spec']).model_dump(mode='json')
        value['content_hash'] = content_hash('PlanVersion', value)
    return PlanVersion.model_validate(value)


async def bind_execution_plan(service, plan, *, expected_target=None):
    from .analysis_context import current_analysis_target, execution_bindings
    neutral = plan_spec(plan)
    target = await current_analysis_target(service)
    # An optional caller target constrains this command, never the saved plan.
    require_requested_target(expected_target, target)
    bindings, _ = await execution_bindings(service, neutral.legs, target)
    await service.guard.guard(target)
    return OptionExecutionSpec.model_validate({
        **neutral.model_dump(mode='json'), 'protocol': 'option-execution/1.0',
        'execution_target': target.model_dump(mode='json'),
        'bindings': [binding.model_dump(mode='json') for binding in bindings],
    })



def require_requested_target(expected_target, actual_target):
    from ati_shared_sdk.common.options.errors import require
    require(expected_target is None or expected_target == actual_target,
        "EXECUTION_TARGET_CHANGED", "Current execution target differs from the explicitly requested target.")
