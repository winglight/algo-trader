"""Bind economic option plans to the Runner-owned current native connection."""
from datetime import datetime, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionContract, OptionContractKey, QualificationBatch, QualificationRequest,
    option_from_payload,
)
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ContractBinding, OptionExecutionSpec, OptionPlanSpec
from ati_shared_sdk.common.options.semantics import execution_status_available


async def resolve_bindings(app, runtime, legs):
    from .options_routes import read_native

    target = await runtime.current_target()
    scope = runtime.scope(target)
    contracts = tuple(OptionContract(
        canonical_id=leg.contract.contract_id,
        key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})),
        last_trade_at=None, exercise_cutoff_at=None, calendar_version=None, status='UNKNOWN',
    ) for leg in legs)
    expected = {contract.canonical_id: contract.key for contract in contracts}
    request = QualificationRequest(**dataclass_to_payload(scope), contracts=contracts)
    batch = option_from_payload(QualificationBatch, await read_native(
        app, runtime, request, QualificationBatch, 'qualify_option_contracts'))
    found = {item.canonical_id: item for item in batch.results}
    require(set(found) == set(expected), 'CONTRACT_QUALIFICATION_REQUIRED',
            'Every economic leg needs a native contract.')
    caps = option_from_payload(OptionCapabilities, await read_native(
        app, runtime, scope, OptionCapabilities, 'option_capabilities'))
    now = datetime.now(timezone.utc)
    require(utc_datetime(caps.observed_at) <= now < utc_datetime(caps.expires_at),
            'CAPABILITY_EXPIRED', 'Native metadata needs refresh.')
    bindings = []
    for leg in legs:
        item = found[leg.contract.contract_id]
        native = item.binding
        require(item.status == 'EXACT' and native is not None and item.contract is not None
                and item.contract.key == expected[leg.contract.contract_id],
                'CONTRACT_QUALIFICATION_REQUIRED',
                'Native qualification must match the economic contract.')
        require(native.adapter_id == caps.adapter_id and native.adapter_version == caps.adapter_version,
                'CONTRACT_BINDING_CHANGED', 'Native qualification source changed.')
        ticks = {shape.net_tick for shape in caps.shapes
                 if shape.structure == ('LONG_CALL' if leg.contract.right == 'C' else 'LONG_PUT')
                 and shape.max_legs == 1 and not shape.native_combo
                 and execution_status_available(shape.capability.status, target)
                 and shape.net_tick is not None}
        require(len(ticks) == 1, 'PRICE_TICK_UNKNOWN',
                'Native single-contract tick metadata is required.')
        bindings.append(ContractBinding(
            leg_id=leg.leg_id, contract_id=leg.contract.contract_id,
            broker=target.broker, environment=target.environment,
            profile_id=target.profile_id, generation=target.expected_generation,
            provider_contract_id=native.broker_contract_id, local_symbol=native.local_symbol,
            exchange=native.exchange, trading_class=None, min_tick=next(iter(ticks)),
            qualified_at=native.qualified_at, metadata_hash=digest(leg.contract.model_dump(mode='json')),
        ))
    await runtime.guard(scope)
    return target, bindings, caps


async def bind_plan(app, runtime, plan):
    plan = OptionPlanSpec.model_validate(plan)
    target, bindings, _ = await resolve_bindings(app, runtime, plan.legs)
    return OptionExecutionSpec.model_validate({
        **plan.model_dump(mode='json'), 'protocol': 'option-execution/1.0',
        'execution_target': target.model_dump(mode='json'),
        'bindings': [binding.model_dump(mode='json') for binding in bindings],
    })
