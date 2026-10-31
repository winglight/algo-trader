"""Resolve economic legs through the current Runner, independent of import history."""
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, QualificationRequest
from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import ContractBinding


async def current_analysis_target(service):
    target = await service.guard.current()
    return target


async def resolve_legs(service, legs, target):
    """No provider IDs are inherited from the source review or another account."""
    require(service.proposals is not None, 'OPTION_MARKET_UNAVAILABLE', 'Local Market is unavailable.')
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
    return found


async def execution_bindings(service, legs, target=None):
    from algo_trader_broker_sdk.options import option_from_payload
    from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
    result=await service.guard.bind_contracts(legs)
    return ([ContractBinding.model_validate(item) for item in result['bindings']],
            option_from_payload(OptionCapabilities,result['capabilities']))
