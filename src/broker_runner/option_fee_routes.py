"""Current-profile fee assumptions; no caller-selected broker profile or order authority."""
from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .option_fee_profiles import IBOptionFeeProfiles, fee_sdk
from .options_routes import _authorize

router = APIRouter(prefix="/broker/options/v1/fees", tags=["broker-option-fees"])
READERS = frozenset({"risk", "options", "market"})


async def _source(request):
    runtime = _authorize(request, READERS)
    require(not request.query_params, "OPTIONS_CONTRACT_INVALID", "Fee reads do not accept profile overrides.")
    await runtime.switch_guard()
    profile_id = runtime.active_profile()
    require(profile_id and await runtime.selected_profile() == profile_id,
        "EXECUTION_TARGET_CHANGED", "The current broker profile changed.")
    service = IBOptionFeeProfiles(runtime.profiles)
    source = await service.source(profile_id)
    require(runtime.active_profile() == profile_id and await runtime.selected_profile() == profile_id,
        "EXECUTION_TARGET_CHANGED", "The current broker profile changed during fee source read.")
    return runtime, service, source


async def _bound_source(runtime, service, source):
    if not source["configured"]:
        return None
    target = await runtime.current_target()
    require(target.profile_id == source["profile_id"], "EXECUTION_TARGET_CHANGED", "Fee source must match the current verified broker binding.")
    checked = await service.source(source["profile_id"])
    require(checked == source, "EXECUTION_TARGET_CHANGED", "Fee profile changed during binding verification.")
    await runtime.guard(runtime.scope(target))
    require(await service.source(source["profile_id"]) == source, "EXECUTION_TARGET_CHANGED",
        "Fee assumptions changed while guarding the actual broker binding.")
    sdk = fee_sdk()
    return sdk.IBKROptionFeeProfileSource(context=target, profile_id=source["profile_id"],
        profile_revision=source["profile_revision"], connection_revision=source["connection_revision"],
        config=sdk.IBKROptionFeeConfig.model_validate(source["config"]), config_hash=source["config_hash"]).model_dump(mode="json")


@router.post("/current")
async def current_option_fees(request: Request):
    require(strict_json_loads(await request.body()) == {}, "OPTIONS_CONTRACT_INVALID",
        "Current fee source is resolved by Broker Runner, not a request profile.")
    runtime, service, source = await _source(request)
    return fee_sdk().IBKROptionFeeSourceResponse.model_validate(
        {**source, "profile_source": await _bound_source(runtime, service, source)}).model_dump(mode="json")


@router.post("/estimate")
async def estimate_option_fees(request: Request):
    """Bound entry evidence. Research/UI use profile settings and pure SDK estimates."""
    runtime, service, source = await _source(request)
    sdk = fee_sdk()
    try:
        query = sdk.IBKROptionFeeQuery.model_validate(strict_json_loads(await request.body()))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "Fee estimate requires the installed economic-leg query schema.") from exc
    require(source["configured"], "IB_OPTION_FEE_CONFIG_REQUIRED",
        "Save explicit IB profile fee assumptions before requesting an estimate.")
    result = sdk.estimate(sdk.IBKROptionFeeConfig.model_validate(source["config"]), query)
    checked = await service.source(source["profile_id"])
    require(runtime.active_profile() == source["profile_id"]
        and await runtime.selected_profile() == source["profile_id"] and checked == source,
        "EXECUTION_TARGET_CHANGED", "Fee profile assumptions changed during estimation.")
    return sdk.IBKROptionFeeEstimateResponse.model_validate(
        {"profile_source": await _bound_source(runtime, service, source), "estimate": result}).model_dump(mode="json")
