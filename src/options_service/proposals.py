"""Durable Local drafts and quote proposals; none grants trading authority."""

import asyncio
from datetime import timedelta
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import expiry_risk, quote_boundary_limit, quote_value, signed_net
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.models import ExecutionTarget, JobAccepted, OptionExecutionSpec, OptionPlanSpec, TemplatePin
from ati_shared_sdk.common.options.semantics import execution_status_available

from .repository import checked, row, wire
from .research_proposals import model_proposals, pricing_clock
from .model_plan import ModelPlanInput
from .algorithm_pricing import PriceAlgorithmAdoption


T01 = {"algorithm": "quote-boundary/1", "pricing": "CROSS_BID_ASK_PLUS_BUFFER",
       "rounding": "FLOOR_CERTIFIED_NET_TICK", "max_adverse_slippage": "0"}


def check_quote_proposal_window(proposal, now):
    # Choosing a frozen draft is separate from an executable market snapshot.
    # The prototype keeps a comparison for 60 seconds; preview/start still
    # acquire current quotes under the execution policy's short freshness bound.
    deadline=utc_datetime(proposal['valuation_at'])+timedelta(seconds=60)
    if proposal.get('target_at'):
        deadline=min(deadline,utc_datetime(proposal['target_at']))
    require(now < deadline,'PROPOSAL_STALE','Refresh quotes and generate another proposal.')
T01_PIN = {"template_id": "T01", "version": 1, "kind": "PRICING", "content_hash": digest(T01)}


class LegPriceInput(EvidenceModel):
    leg_id: Identifier
    selected_source: Literal["A", "B", "MANUAL"]
    manual_price: str | None = None
    override_reason: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def manual(self):
        if self.selected_source == "MANUAL":
            require(self.manual_price is not None and decimal_value(self.manual_price) >= 0
                    and bool(self.override_reason and self.override_reason.strip()),
                    "MANUAL_PRICE_REASON_REQUIRED", "Manual premiums need a nonnegative Decimal and an explanation.")
        else:
            require(self.manual_price is None and self.override_reason is None,
                    "PRICE_SOURCE_INVALID", "Quote selection cannot contain manual values.")
        return self


class SaveDraft(ModelPlanInput):
    price_algorithm_adoption: PriceAlgorithmAdoption | None = None
    @model_serializer(mode='wrap')
    def retain_quote_wire(self,handler):
        wire=handler(self)
        if self.model_policy is None:wire.pop('model_policy',None)
        if self.price_algorithm_adoption is None:wire.pop('price_algorithm_adoption',None)
        return wire
    workspace_estimate_id: str | None = None
    workspace_estimate_hash: Hash | None = None
    expected_version: int = Field(ge=1)
    spec: OptionExecutionSpec | OptionPlanSpec
    price_inputs: list[LegPriceInput] = Field(min_length=1, max_length=4)
    adverse_buffer: str
    total_fee_bound_cash: str

    @model_validator(mode="after")
    def inputs(self):
        require(len({item.leg_id for item in self.price_inputs}) == len(self.price_inputs)
                and {item.leg_id for item in self.price_inputs} == {leg.leg_id for leg in self.spec.legs},
                "CONTRACT_MISMATCH", "Draft pricing needs one source per leg.")
        require(decimal_value(self.adverse_buffer) >= 0 and decimal_value(self.total_fee_bound_cash) >= 0,
                "PRICE_INPUT_INVALID", "Buffer and assumed fee bound must be nonnegative.")
        require(len("; ".join(item.override_reason for item in self.price_inputs if item.override_reason)) <= 1000,
                "MANUAL_PRICE_REASON_TOO_LONG", "Combined override reasons must fit the frozen confirmation record.")
        if self.spec.exit_policy.rule:
            refs = {r.leg_id:r for r in self.spec.exit_policy.rule.leg_prices}
            for field,key in [('entry_signed_limit','entry'),('initial_stop_value','stop'),('take_profit_value','take_profit')]:
                policy = self.spec.order_policy if key == 'entry' else self.spec.exit_policy
                expected = sum(leg.ratio*decimal_value(getattr(refs[leg.leg_id],key)) for leg in self.spec.legs)
                require(getattr(policy,field) is not None and decimal_value(getattr(policy,field)) == expected,
                    'LEG_PRICE_TOTAL_MISMATCH', 'Combination references must equal the signed fixed-leg totals.')
            for source in self.price_inputs:
                if source.selected_source == 'MANUAL':
                    require(source.manual_price == refs[source.leg_id].entry,
                            'PRICE_ESTIMATE_CHANGED', 'Manual entry and its retained reference must agree.')
        elif (self.spec.exit_policy.profit_gate or self.model_policy
                or self.spec.plan_profile=='T07' and self.spec.exit_policy.trailing_enabled) and all(source.selected_source=='MANUAL' for source in self.price_inputs):
            references={source.leg_id:decimal_value(source.manual_price) for source in self.price_inputs}
            require(sum(leg.ratio*references[leg.leg_id] for leg in self.spec.legs)==decimal_value(self.spec.order_policy.entry_signed_limit),
                'LEG_PRICE_TOTAL_MISMATCH','Combination entry must equal its explicit signed leg references.')
        return self


class AdoptProposal(EvidenceModel):
    algorithm_recommendation_id: str | None = None
    algorithm_selection_reason: str | None = Field(default=None,max_length=2000)
    expected_version: int = Field(ge=1)
    proposal_hash: Hash
    variant_id: Literal["T01", "CUSTOM","T03","T05","T02","T04","T06","T07","T08","T09","T10"]
    model_template_pin: TemplatePin | None = None

    @model_serializer(mode="wrap")
    def quote_adoption(self, handler):
        wire=handler(self)
        if self.model_template_pin is None:
            wire.pop("model_template_pin",None)
        if self.algorithm_recommendation_id is None:wire.pop('algorithm_recommendation_id',None)
        if self.algorithm_selection_reason is None:wire.pop('algorithm_selection_reason',None)
        return wire


class LocalProposalService:
    def __init__(self, service, *, market, feed, model_source=None):
        self.service, self.repository, self.market, self.feed = service, service.repository, market, feed
        self.model_source = model_source

    async def get(self, proposal_id, subject):
        async with self.repository.sessions() as session:
            saved = await row(session, "SELECT * FROM option_local_proposal WHERE proposal_id=:id", {"id": proposal_id})
            if saved is None:
                raise OptionDomainError("PROPOSAL_NOT_FOUND", "Proposal was not found.", status=404)
            await self.repository.basket(session, saved["basket_id"], subject)
            return checked(saved["payload"], saved["payload_hash"])

    async def save_draft(self, request, subject, command_id, *, receipt_kind="DRAFT", receipt_request=None, refresh_context=None,selection_metadata=None,publish=False):
        await self.service.check_plan_source(request.spec, subject,model_policy=request.model_policy,source_context=refresh_context)
        if isinstance(request.spec, OptionExecutionSpec):
            await self.service.guard.guard(request.spec.execution_target)
        body, basket_id = request.model_dump(mode="json"), request.spec.basket_id
        receipt_request = body if receipt_request is None else receipt_request
        async with self.repository.sessions() as session:
            basket = await self.repository.basket(session, basket_id, subject, lock=True)
            prior = await self.repository.previous(session, basket_id, subject, command_id, receipt_kind, receipt_request)
            if prior:
                return prior
            self.repository.version(basket, request.expected_version)
            # A future draft is separate from the active round's frozen plan.
            # Confirmation remains blocked until that round has completed.
            require(request.spec.plan_version == basket["plan_version"] + 1,
                    "PLAN_VERSION_CONFLICT", "Draft must name the next plan version.")
            result = {"basket_id": basket_id, "resource_version": request.expected_version + 1, **body}
            from ati_shared_sdk.common.options.plan_profiles import execution_algorithm
            algorithm=execution_algorithm(request.spec)
            if algorithm['selected']:
                result['algorithm_selection']=selection_metadata or dict(source='USER',candidate_id=algorithm['profile'] or algorithm['label'])
            if request.price_algorithm_adoption is not None:
                from .algorithm_pricing import validate_adoption
                result['pricing_algorithm_selection']=await validate_adoption(self.repository,session,basket_id,subject,request.price_algorithm_adoption,request)
            from .workspace_estimates import validate_draft_estimate
            layers = await validate_draft_estimate(self.repository, session, basket_id, request)
            if layers is not None: result['price_layers'] = layers
            if publish:
                from .saved_plans import publish_saved_plan
                result = await publish_saved_plan(self.repository,session,basket,result)
            else:
                await self._draft(session, basket_id, result)
            await self.repository.receipt(session, basket_id, subject, command_id, receipt_kind, receipt_request, result)
            return result

    async def _draft(self, session, basket_id, result):
        from .plan_binding import plan_spec, plan_hash
        result['spec'] = plan_spec(result['spec']).model_dump(mode='json')
        if result.get('model_policy') is not None:
            result['model_policy'] = {**result['model_policy'], 'spec_hash': plan_hash(result['spec'])}
        await session.execute("""INSERT INTO option_local_draft (basket_id,payload,payload_hash)
            VALUES (:id,:payload,:hash) ON DUPLICATE KEY UPDATE payload=:payload,payload_hash=:hash""",
            {"id": basket_id, "payload": wire(result), "hash": digest(result)})
        await session.execute("UPDATE option_local_basket SET resource_version=resource_version+1 WHERE basket_id=:id", {"id": basket_id})

    async def generate(self, basket_id, request, subject, command_id, *, research_inputs=None, server_request=None):
        body = request.model_dump(mode="json")
        if server_request is not None:
            body = server_request.model_dump(mode="json")
        elif research_inputs is not None:
            body = {"proposal": body, "model_inputs": research_inputs.model_dump(mode="json")}
        async with self.repository.sessions() as session:
            basket = await self.repository.basket(session, basket_id, subject)
            prior = await self.repository.previous(session, basket_id, subject, command_id, "PROPOSAL", body)
            if prior:
                return prior
            self.repository.version(basket, request.expected_version)
            saved = await row(session, "SELECT * FROM option_local_draft WHERE basket_id=:id", {"id": basket_id})
            require(saved is not None, "PLAN_DRAFT_REQUIRED", "Save explicit execution preferences before generating proposals.")
            draft = checked(saved["payload"], saved["payload_hash"])
            require(draft["spec"]["plan_version"] == basket["plan_version"] + 1,
                    "PLAN_DRAFT_REQUIRED", "Save preferences for the next plan before generating another proposal.")
        selected_pins=[item.model_dump(mode='json') for item in request.template_pins]
        draft_pins=draft['spec']['template_pins']
        require(not selected_pins or selected_pins==draft_pins or selected_pins==[T01_PIN] and not draft_pins,
            'TEMPLATE_NOT_APPLIED','Apply installed templates to the draft before generating proposals.')
        from .template_installation import installed_definition
        from ati_shared_sdk.common.options.plan_profiles import is_release_pin
        for pin in draft_pins:
            if pin!=T01_PIN and not is_release_pin(pin):await installed_definition(self.repository,subject,pin)
        pricing_pin=next((pin for pin in draft_pins if pin['kind']=='PRICING'),T01_PIN)
        if is_release_pin(pricing_pin):pricing_pin=T01_PIN
        retained_pins=[pin for pin in draft_pins if pin['kind']!='PRICING']
        from .plan_binding import bind_execution_plan
        spec = await bind_execution_plan(self.service, draft['spec'])
        from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy
        draft_model = OptionModelEntryPolicy.model_validate(draft["model_policy"]) if draft.get("model_policy") else None
        if draft_model is not None:
            from .plan_binding import plan_spec
            original_spec = (OptionExecutionSpec.model_validate(draft['spec'])
                if draft['spec'].get('protocol') == 'option-execution/1.0' else plan_spec(draft['spec']))
            draft_model.check_spec(original_spec)
            from ati_shared_sdk.common.options.contract import content_hash
            draft_model = OptionModelEntryPolicy.model_validate({**draft_model.model_dump(mode='json'),
                'spec_hash':content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))})
        current = await self.service.check_plan_source(spec, subject,model_policy=draft_model)
        fixed_target=request.target_at
        if draft_model is not None:
            require(request.target_at is None or utc_datetime(request.target_at)==utc_datetime(draft_model.target_at),
                "TARGET_CHANGED","Quote refresh cannot move the adopted model target.")
            fixed_target=draft_model.target_at

        await self.service.guard.guard(spec.execution_target)
        query = OptionMarketQuery(context=spec.execution_target, legs=spec.legs, bindings=spec.bindings,
            purpose="ENTRY", feed=self.feed, max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
        server_evidence = None
        if server_request is not None:
            require(self.model_source is not None, "MODEL_SOURCE_UNCONFIGURED", "Server model reference inputs are not configured.")
            research_inputs, server_evidence, market = await self.model_source.inputs(self.market,spec,
                request.groups,server_request,feed=self.feed)
        else:
            market = await self.market.snapshot(query)
        await self.service.guard.guard(spec.execution_target)
        async with self.repository.sessions() as session:
            basket = await self.repository.basket(session, basket_id, subject, lock=True)
            prior = await self.repository.previous(session, basket_id, subject, command_id, "PROPOSAL", body)
            if prior:
                return prior
            self.repository.version(basket, request.expected_version)
            now = await self.repository.now(session)
            clock = pricing_clock(current["origin"], fixed_target, utc_string(now))
            quotes = {quote.contract_id: quote for quote in market.quotes}
            value = quote_value(spec.legs, market.quotes, now=now, purpose="ENTRY",
                max_age_ms=query.max_age_ms, max_leg_skew_ms=query.max_leg_skew_ms,
                allowed_sources=frozenset({(spec.execution_target.broker, market.feed)}), execution_target=spec.execution_target)
            reasons = list(value.reasons) + list(market.quality_reasons)
            if not market.executable or now >= utc_datetime(market.expires_at):
                reasons.append("QUOTE_NOT_EXECUTABLE")
            shape = market.execution_shape
            tick = shape.get("net_tick") if shape and execution_status_available(shape["capability"]["status"], spec.execution_target) else None
            if tick is None:
                reasons.append("PRICE_TICK_UNKNOWN")
            inputs = {item["leg_id"]: item for item in draft["price_inputs"]}
            layers, manual_prices = [], {}
            retained = {item["leg_id"]: item for item in draft.get("price_layers", [])}
            frozen_refs = {item.leg_id:item for item in spec.exit_policy.rule.leg_prices} if spec.exit_policy.rule else {}
            for leg in spec.legs:
                quote, source = quotes.get(leg.contract.contract_id), inputs[leg.leg_id]
                reference = source["manual_price"] if source["selected_source"] == "MANUAL" else (
                    (quote.ask if leg.ratio > 0 else quote.bid) if quote and source["selected_source"] == "A" else None)
                if leg.leg_id in frozen_refs:
                    reference = frozen_refs[leg.leg_id].entry
                if reference is not None:
                    manual_prices[leg.contract.contract_id] = reference
                layers.append({"leg_id": leg.leg_id, "signed_ratio": leg.ratio,
                    "quantity": abs(leg.ratio) * request.groups, "multiplier": leg.contract.multiplier,
                    "a": quote.model_dump(mode="json") if quote else None,
                    "b": {"model_price": None, "research_only": True,
                          "reason_codes": ["IV_INPUT_UNAVAILABLE",
                                           "UNDERLYING_QUOTE_MISSING", "RATE_CURVE_MISSING",
                                           "DIVIDEND_COVERAGE_UNKNOWN", "MODEL_CALENDAR_MISSING"]},
                    **retained.get(leg.leg_id, {}), **source, "effective_reference_price": reference})
            variants = []
            for kind in ("T01", "CUSTOM"):
                quoted_layers = []
                missing = list(reasons)
                if kind == "CUSTOM" and len(manual_prices) != len(spec.legs):
                    missing.append("QUOTE_MISSING")
                limit = None
                if not missing:
                    limit = decimal_string(quote_boundary_limit(decimal_string(value.value) if kind == "T01"
                        else decimal_string(signed_net(spec.legs, manual_prices)),
                        adverse_buffer=draft["adverse_buffer"] if kind == "T01" else "0", certified_net_tick=tick))
                candidate = None
                risk = None
                if limit is not None:
                    candidate = spec.model_dump(mode="json")
                    candidate.pop('plan_profile',None)
                    candidate["groups"] = request.groups
                    candidate["order_policy"]["entry_signed_limit"] = limit
                    if kind == "T01" and spec.exit_policy.rule:
                        from ati_shared_sdk.common.options.workspace_pricing import workspace_prices
                        from ati_shared_sdk.common.options.models import OptionValuationScenario
                        scenario = {**spec.valuation_scenario.model_dump(mode='json'), 'algorithm':'quote'} if spec.valuation_scenario else dict(algorithm='quote',opinion_enabled=False,path='none',entry_spot='0',stop_spot='0',target_spot='0',iv_shift_points='0',target_profit_cash='0',target_at=None,entry_at=None)
                        quoted_layers = workspace_prices(spec.legs,spec.bindings,market.quotes,OptionValuationScenario.model_validate(scenario),groups=request.groups,buffer=draft['adverse_buffer'],fee_cash=draft['total_fee_bound_cash'])
                        candidate['valuation_scenario'] = scenario
                        candidate['exit_policy']['rule']['leg_prices'] = [v['reference'] for v in quoted_layers]
                        candidate['order_policy']['entry_signed_limit'] = decimal_string(sum(leg.ratio*decimal_value(v['reference']['entry']) for leg,v in zip(spec.legs,quoted_layers)))
                        limit = candidate['order_policy']['entry_signed_limit']
                        for key,field in [('stop','initial_stop_value'),('take_profit','take_profit_value')]:
                            candidate['exit_policy'][field] = decimal_string(sum(leg.ratio*decimal_value(v['reference'][key]) for leg,v in zip(spec.legs,quoted_layers)))
                    if kind == "T01":
                        candidate["order_policy"]["max_adverse_slippage"] = "0"
                        if not any(pin["kind"]=="TIMING" for pin in retained_pins):
                            candidate["entry_policy"]["trigger"] = "IMMEDIATE_WHEN_ELIGIBLE"
                    candidate["template_pins"] = retained_pins + [pricing_pin] if kind == "T01" else retained_pins
                    candidate["confirmation"].update(confirmed_by=subject, confirmed_at=utc_string(now),
                        review_snapshot_hash=market.snapshot_hash,
                        quote_as_of=utc_string(value.as_of), manual_override_reason=(
                            ("; ".join(item["override_reason"] for item in draft["price_inputs"] if item["override_reason"]) or None)
                            if kind == "CUSTOM" else None))
                    candidate = OptionExecutionSpec.model_validate(candidate).model_dump(mode="json")
                    payoff = expiry_risk(spec.legs, entry_signed_price=limit, groups=request.groups,
                        total_fee_bound_cash=draft["total_fee_bound_cash"])
                    risk = {"max_loss_cash": decimal_string(payoff.max_loss_cash) if payoff.max_loss_cash is not None else None,
                        "unbounded": payoff.unbounded, "assumed_fee_bound_cash": draft["total_fee_bound_cash"]}
                    if payoff.unbounded:
                        missing.append("UNBOUNDED_RISK")
                variants.append({"variant_id": kind, "entry_signed_limit": limit, "spec": candidate,
                    "requires_model": False, "research_only": False,
                    "price_layers": ([{**item, "selected_source": "A", "effective_reference_price":
                        (item["a"]["ask"] if item["signed_ratio"] > 0 else item["a"]["bid"]) if item["a"] else None,
                        "override_reason": None} for item in layers] if kind == "T01" and not spec.exit_policy.rule else [{**item, "selected_source":"A", "effective_reference_price":item["a_price"], "manual_price":None, "override_reason":None} for item in quoted_layers] if kind == "T01" else layers),
                    "expiry_risk_cash": risk, "available": not missing, "reason_codes": sorted(set(missing))})
            from .quote_plan_profiles import alternatives
            model_evidence, research_variants = model_proposals(current["origin"], clock, layers)
            model_inputs = None
            if research_inputs is not None:
                model_inputs = research_inputs.model_dump(mode="json")
                if tick is None or any(quote.bid is None or quote.ask is None for quote in quotes.values()) or len(quotes) != len(spec.legs):
                    for variant in research_variants:
                        variant["reason_codes"] = sorted(set(variant["reason_codes"] + ["PRICE_TICK_UNKNOWN" if tick is None else "QUOTE_MISSING"]))
                else:
                    from ati_shared_sdk.common.options.model_pricing import calculate_research_proposals
                    calculated = await asyncio.to_thread(calculate_research_proposals, spec.legs, research_inputs,
                        valuation_at=clock["valuation_at"], target_at=clock["target_at"], groups=request.groups,
                        net_tick=tick, maximum_signed_debit=spec.order_policy.entry_signed_limit,
                        adverse_buffer=draft["adverse_buffer"], total_fee_bound_cash=draft["total_fee_bound_cash"],
                        spreads={key:decimal_string(decimal_value(quote.ask)-decimal_value(quote.bid)) for key,quote in quotes.items()},
                        max_age_ms=query.max_age_ms, max_leg_skew_ms=query.max_leg_skew_ms)
                    current_model = {item["leg_id"]: item for item in calculated["price_layers"]}
                    for layer in layers:
                        modeled = current_model[layer["leg_id"]]
                        layer["b"] = {"model_price": modeled["model_price"], "research_only": True,
                                      "valuation": modeled["valuation"], "input_basis": server_evidence["input_basis"] if server_evidence is not None else calculated["input_basis"],
                                      "reason_codes": modeled["valuation"]["reason_codes"]}
                    model_evidence = {key:value for key,value in calculated.items() if key not in {"price_layers", "variants"}}
                    model_evidence.update(available=True, reason_codes=[], **clock)
                    research_variants = [{**variant, "price_layers": layers, "model_evidence": model_evidence} for variant in calculated["variants"]]
            if server_evidence is not None:
                model_evidence.update(server_evidence)
            variants.extend(alternatives(variants[0], draft, market, now=now,
                threshold_variant=next((v for v in research_variants if v['variant_id']=='T03'),None),
                stress_variant=next((v for v in research_variants if v['variant_id']=='T06'),None)))
            variants.extend(v for v in research_variants if v['variant_id']!='T06')
            result = {"proposal_id": self.repository.operation_id(basket_id, subject, command_id),
                "basket_id": basket_id, "resource_version": request.expected_version, "basket_hash": digest(draft), "groups":request.groups,
                **clock,
                "pricing_template_pin": pricing_pin, "input_hash": digest([draft, body, clock, market.model_dump(mode="json")] +
                    ([server_evidence,model_inputs] if server_evidence is not None else [])),
                "price_layers": layers, "market_evidence": market.model_dump(mode="json"), "variants": variants,
                "model_evidence": model_evidence,
                **({"model_inputs": model_inputs} if model_inputs is not None else {})}
            result["job"] = JobAccepted(job_id=result["proposal_id"], status="SUCCEEDED", resource_id=result["proposal_id"],
                resource_version=request.expected_version, status_url="/options-api/v1/proposal-jobs/" + result["proposal_id"],
                correlation_id=command_id).model_dump(mode="json")
            result["proposal_hash"] = digest(result)
            await session.execute("INSERT INTO option_local_proposal (proposal_id,basket_id,payload,payload_hash) VALUES (:id,:basket,:payload,:hash)",
                {"id": result["proposal_id"], "basket": basket_id, "payload": wire(result), "hash": digest(result)})
            await self.repository.receipt(session, basket_id, subject, command_id, "PROPOSAL", body, result)
            return result

    async def adopt(self, basket_id, proposal_id, request, subject, command_id):
        body = {"proposal_id": proposal_id, **request.model_dump(mode="json")}
        # Same-key replay precedes source refresh or Risk re-evaluation.
        async with self.repository.sessions() as session:
            await self.repository.basket(session,basket_id,subject)
            prior=await self.repository.previous(session,basket_id,subject,command_id,"ADOPT",body)
            if prior:return prior
        model_candidate=None
        require(request.variant_id!='CUSTOM','ALGORITHM_SELECTION_REQUIRED','Adopt an explicit algorithm; a manual-price comparison cannot be adopted as an algorithm.')
        from .algorithm_selection import choice_metadata
        selection=await choice_metadata(self.repository,basket_id,subject,request.expected_version,request.variant_id,
            request.algorithm_recommendation_id,proposal_id=proposal_id,manual_reason=request.algorithm_selection_reason)
        if request.variant_id in {"T03","T04","T05","T06"}:
            from .model_adoption import candidate
            model_candidate=await candidate(self.service,basket_id,proposal_id,request,subject,command_id)
        else:
            require(request.model_template_pin is None,"MODEL_POLICY_CHANGED","Quote adoption does not accept a model pin.")
        current = await self.repository.read(basket_id, subject)
        async with self.repository.sessions() as session:
            basket = await self.repository.basket(session, basket_id, subject, lock=True)
            prior = await self.repository.previous(session, basket_id, subject, command_id, "ADOPT", body)
            if prior:
                return prior
            self.repository.version(basket, request.expected_version)
            # Adoption only revises the next draft; the running plan stays frozen.
            saved = await row(session, "SELECT * FROM option_local_proposal WHERE proposal_id=:id AND basket_id=:basket",
                {"id": proposal_id, "basket": basket_id})
            if saved is None:
                raise OptionDomainError("PROPOSAL_NOT_FOUND", "Proposal was not found.", status=404)
            proposal = checked(saved["payload"], saved["payload_hash"])
            require(proposal["proposal_hash"] == request.proposal_hash and proposal["resource_version"] == request.expected_version,
                    "PROPOSAL_CHANGED", "Proposal belongs to another draft version.")
            now = await self.repository.now(session)
            if model_candidate is None:
                check_quote_proposal_window(proposal,now)
            else:
                require(now<utc_datetime(model_candidate["model_adoption_review"]["evidence"]["expires_at"]),
                    "PLAN_REVIEW_EXPIRED","Model adoption needs its fresh independent review.")
            variant = next(item for item in proposal["variants"] if item["variant_id"] == request.variant_id)
            require(model_candidate is not None or variant["available"], "PROPOSAL_BLOCKED", "This variant lacks executable inputs.")
            if variant.get("requires_model"):
                require(proposal["target_at"] is None or now < utc_datetime(proposal["target_at"]),
                        "TARGET_EXPIRED", "Target has expired.")
            draft_row = await row(session, "SELECT * FROM option_local_draft WHERE basket_id=:id", {"id": basket_id})
            draft = checked(draft_row["payload"], draft_row["payload_hash"])
            require(digest(draft) == proposal["basket_hash"], "PROPOSAL_CHANGED", "Draft inputs have changed.")
            require(model_candidate is not None or not draft.get("model_policy"),"MODEL_POLICY_CHANGED",
                "Apply quote pricing before adopting a quote-only alternative.")
            result = {**draft, "spec": model_candidate["spec"] if model_candidate else variant["spec"], "resource_version": request.expected_version + 1,
                "algorithm_selection":selection,
                "adopted_proposal_id": proposal_id, "adopted_variant_id": request.variant_id,
                "price_layers": variant["price_layers"]}
            if model_candidate is not None:
                result.update(model_candidate)
            require(result['spec']['plan_version'] == basket['plan_version'] + 1,
                    'PLAN_VERSION_CONFLICT', 'Adoption must revise the next plan version.')
            from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
            require_execution_algorithm(result['spec'])
            await self._draft(session, basket_id, result)
            await self.repository.receipt(session, basket_id, subject, command_id, "ADOPT", body, result)
            return result
