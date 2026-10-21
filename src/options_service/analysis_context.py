"""Resolve economic legs through the current Runner, independent of import history."""
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, QualificationRequest
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import ContractBinding


async def current_analysis_target(service):
    target = await service.guard.current()
    await service.guard.guard(target)
    return target


async def resolve_legs(service, legs, target):
    """No provider IDs are inherited from the source review or another account."""
    require(service.proposals is not None, 'OPTION_MARKET_UNAVAILABLE', 'Local Market is unavailable.')
    await service.guard.guard(target)
    contracts = tuple(OptionContract(canonical_id=leg.contract.contract_id,
        key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})),
        last_trade_at=None, exercise_cutoff_at=None, calendar_version=None, status='UNKNOWN') for leg in legs)
    batch = await service.proposals.market.resolve(target, QualificationRequest(
        **dataclass_to_payload(market_scope(target)), contracts=contracts))
    found = {value.canonical_id: value for value in batch.results}
    require(set(found) == {leg.contract.contract_id for leg in legs},
        'CONTRACT_QUALIFICATION_REQUIRED', 'Current connection must resolve every economic leg.')
    for contract in contracts:
        value = found[contract.canonical_id]
        require(value.status == 'EXACT' and value.binding is not None and value.contract is not None
            and value.contract.key == contract.key and value.binding.canonical_id == contract.canonical_id,
            'CONTRACT_QUALIFICATION_REQUIRED', 'Current connection must match the exact economic contract.')
    await service.guard.guard(target)
    return found


async def execution_bindings(service, legs, target):
    from .preferences import single_contract_tick
    found = await resolve_legs(service, legs, target)
    # Native qualification can outlast the short capability TTL. Read the
    # adapter metadata after it finishes, retaining the original source clock.
    capabilities = await service.proposals.market.capabilities(target)
    async with service.repository.sessions() as session:
        now = await service.repository.now(session)
    require(utc_datetime(capabilities.observed_at) <= now < utc_datetime(capabilities.expires_at),
        'CAPABILITY_EXPIRED', 'Refresh current adapter metadata before pricing.')
    bindings = []
    for leg in legs:
        native = found[leg.contract.contract_id].binding
        require(native.adapter_id == capabilities.adapter_id and native.adapter_version == capabilities.adapter_version,
            'CONTRACT_BINDING_CHANGED', 'Qualification and capabilities must describe the same adapter.')
        bindings.append(ContractBinding(leg_id=leg.leg_id, contract_id=leg.contract.contract_id,
            broker=target.broker, environment=target.environment, profile_id=target.profile_id,
            generation=target.expected_generation, provider_contract_id=native.broker_contract_id,
            local_symbol=native.local_symbol, exchange=native.exchange, trading_class=None,
            min_tick=single_contract_tick(capabilities,leg.contract.model_dump(mode='json'),target),
            qualified_at=native.qualified_at, metadata_hash=digest(leg.contract.model_dump(mode='json'))))
    return bindings, capabilities
