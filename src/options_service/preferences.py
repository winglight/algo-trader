"""Build editable preferences from retained sources; no client contract mapping."""
from pydantic import Field

from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import (
    OptionEntryPolicy, OptionExitPolicy, OptionOrderPolicy, OptionRiskPolicy, OptionExecutionSpec, OptionValuationScenario,
)
from ati_shared_sdk.common.options.semantics import execution_status_available
from .proposals import LegPriceInput, SaveDraft

ALGORITHM_VERSIONS = dict(valuation="quote-only-1.0.0", entry="option-entry-1.0.0", risk="option-risk-1.0.0",
    exit="option-exit-1.0.0", cashflow="option-cashflow-1.0.0")


def check_draft_reconnection(current, target):
    old = current["execution_target"]
    fresh = target.model_dump(mode="json")
    require(current["status"] in {"DRAFT", "CONFIRMED", "READY", "CLOSED"},
            "PLAN_RECONNECTION_REQUIRED", "An active round must reconcile its original connection first.")
    require(all(old[key] == fresh[key] for key in ("broker", "environment", "account_id", "profile_id"))
            and fresh["expected_generation"] > old["expected_generation"],
            "EXECUTION_TARGET_CHANGED", "Draft reconnection must retain the same broker account and environment.")
    return old


class PlanPreferences(EvidenceModel):
    workspace_estimate_id: str | None = None
    workspace_estimate_hash: str | None = None
    valuation_scenario: OptionValuationScenario | None = None
    expected_version: int = Field(ge=1)
    groups: int = Field(ge=1)
    entry_policy: OptionEntryPolicy
    order_policy: OptionOrderPolicy
    risk_policy: OptionRiskPolicy
    exit_policy: OptionExitPolicy
    price_inputs: list[LegPriceInput] = Field(min_length=1, max_length=4)
    adverse_buffer: str
    total_fee_bound_cash: str


def single_contract_tick(capabilities, contract, target):
    shapes=[value for value in capabilities.shapes
        if value.structure == ('LONG_CALL' if contract['right']=='C' else 'LONG_PUT')
        and value.max_legs==1 and not value.native_combo
        and execution_status_available(value.capability.status,target) and value.net_tick is not None]
    ticks={value.net_tick for value in shapes}
    require(len(ticks)==1,'PRICE_TICK_UNKNOWN',
        'The broker must supply single-contract price tick metadata; no tick is assumed.')
    return next(iter(ticks))


async def save_preferences(service, basket_id, request, subject, command_id):
    body = request.model_dump(mode="json")
    async with service.repository.sessions() as session:
        await service.repository.basket(session, basket_id, subject)
        previous = await service.repository.previous(session, basket_id, subject, command_id, "PREFERENCES", body)
        if previous is not None:
            return previous
    current = await service.repository.read(basket_id, subject)
    origin = current["origin"]
    require(origin is not None, "PLAN_SOURCE_REQUIRED", "An accepted source selection is required.")
    # Reuse the same retained draft's immutable bindings when editing. Initial
    # construction uses the broker's explicit single-contract tick metadata,
    # never guesses a tick from a combo price or a browser value.
    prior = current["draft"] or current["plan"]
    context = current["execution_target"]
    from ati_shared_sdk.common.options.models import ExecutionTarget
    target = ExecutionTarget.model_validate(context)
    refresh_context = None
    try:
        await service.guard.guard(target)
    except OptionDomainError as exc:
        if exc.code not in {"EXECUTION_TARGET_CHANGED", "OPTION_CONTEXT_REQUIRED"}:
            raise
        target = await service.guard.current()
        refresh_context = check_draft_reconnection(current, target)
        await service.guard.guard(target)
        context = target.model_dump(mode="json")
    if prior:
        bindings = prior["spec"]["bindings"]
        if refresh_context is not None:
            bindings = [{**binding, "generation": target.expected_generation} for binding in bindings]
        async with service.repository.sessions() as session:
            now = await service.repository.now(session)
    else:
        require(service.proposals is not None, "PROPOSALS_UNCONFIGURED", "Local Market is required for binding metadata.")
        capabilities = await service.proposals.market.capabilities(target)
        async with service.repository.sessions() as session:
            now = await service.repository.now(session)
        require(utc_datetime(capabilities.observed_at) <= now < utc_datetime(capabilities.expires_at),
                "CAPABILITY_EXPIRED", "Refresh broker metadata before saving preferences.")
        native = {value["canonical_id"]: value for value in origin["bindings"]}
        bindings = []
        for leg in origin["selection"]["legs"]:
            contract, raw = leg["contract"], native[leg["contract"]["contract_id"]]
            tick=single_contract_tick(capabilities,contract,target)
            require(raw["adapter_id"] == capabilities.adapter_id and raw["adapter_version"] == capabilities.adapter_version,
                    "CONTRACT_BINDING_CHANGED", "Review source bindings after an adapter change.")
            bindings.append(dict(leg_id=leg["leg_id"], contract_id=contract["contract_id"], broker=target.broker,
                environment=target.environment, profile_id=target.profile_id, generation=target.expected_generation,
                provider_contract_id=raw["broker_contract_id"], local_symbol=raw["local_symbol"], exchange=raw["exchange"],
                trading_class=None, min_tick=tick, qualified_at=raw["qualified_at"],
                metadata_hash=digest(contract)))
    spec_payload = dict(protocol="option-execution/1.0", basket_id=basket_id,
        selection_hash=origin["selection"]["content_hash"], plan_version=(current["plan"]["version"] if current["plan"] else 0)+1,
        execution_target=context, legs=origin["selection"]["legs"], bindings=bindings, groups=request.groups,
        entry_policy=request.entry_policy, order_policy=request.order_policy, risk_policy=request.risk_policy,
        exit_policy=request.exit_policy, template_pins=[], algorithm_versions=ALGORITHM_VERSIONS,
        confirmation=dict(review_snapshot_hash="0"*64, quote_as_of=utc_string(now), confirmed_by=subject,
            confirmed_at=utc_string(now), manual_override_reason="; ".join(value.override_reason for value in request.price_inputs if value.override_reason) or None))
    if request.valuation_scenario is not None: spec_payload["valuation_scenario"] = request.valuation_scenario
    spec = OptionExecutionSpec.model_validate(spec_payload)
    draft = SaveDraft(workspace_estimate_id=request.workspace_estimate_id, workspace_estimate_hash=request.workspace_estimate_hash, expected_version=request.expected_version, spec=spec, price_inputs=request.price_inputs,
        adverse_buffer=request.adverse_buffer, total_fee_bound_cash=request.total_fee_bound_cash)
    require(service.proposals is not None, "PROPOSALS_UNCONFIGURED", "Local Market proposals are required.")
    return await service.proposals.save_draft(draft, subject, command_id, receipt_kind="PREFERENCES", receipt_request=body, refresh_context=refresh_context)
