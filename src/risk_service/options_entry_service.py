"""Read-only option assessment and recovery of retained unsent orders."""

import asyncio
from datetime import date, datetime, timezone, timedelta
import logging

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_risk import (
    OptionEntryDecision, OptionEntryEvidence, OptionEntryPolicyEvidence, OptionEntryRequest, assess_entry, entry_evidence_expiry,
)
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery

from ati_shared_sdk.common.options.schedule import entry_day, entry_window
from .account_evidence_errors import entry_account_refusal, refusal_reasons


def fixed_quote_entry(request):
    spec = request.spec
    scenario = getattr(spec, 'valuation_scenario', None)
    return (request.model_policy is None and spec.entry_policy.underlying_trigger is None
        and spec.entry_policy.closed_bar_trigger is None
        and (scenario is None or scenario.algorithm == 'quote' and not scenario.opinion_enabled))


async def refresh_quote_cohort(service, request, query, account, market, policy):
    """Reacquire expired independent sources, without renewing their clocks.

    Native costs can complete before a slow Account read or quote retry. Their
    initial five-second acquisition window is separate from the fixed-LMT
    handoff lifetime. Two bounded passes let the lagging sources catch up; the
    ordinary assessment still rejects a cohort that cannot be current together.
    """
    if getattr(policy,'method',None) not in {'BROKER_WHAT_IF', 'NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE', 'NATIVE_OPEN_BROKER_OBSERVED'}:
        return account, market, policy
    for _ in range(2):
        now = datetime.now(timezone.utc)
        reads = {}
        if (now - utc_datetime(account.observation.as_of)).total_seconds()*1000 >= min(5000, request.spec.risk_policy.account_snapshot_max_age_ms):
            reads['account'] = service.guardian.account.snapshot(request.context, refresh=True)
        if market is not None and utc_datetime(market.expires_at) <= now:
            reads['market'] = service.guardian.market.snapshot(query)
        if (now - utc_datetime(policy.as_of)).total_seconds() >= 5 or utc_datetime(policy.expires_at) <= now:
            reads['policy'] = service.policies.policy(request)
        if not reads:
            break
        results = await asyncio.gather(*reads.values(), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        current = dict(zip(reads, results))
        account = current.get('account', account)
        market = current.get('market', market)
        if 'policy' in current:
            policy = OptionEntryPolicyEvidence.model_validate(current['policy'].model_dump(mode='json'))
    return account, market, policy


class OptionEntryService:
    def __init__(self, guardian, *, policies):
        self.guardian, self.policies = guardian, policies

    @property
    def repository(self):
        return self.guardian.repository

    async def evidence(self, request):
        runtime = getattr(self.guardian, '_runtime', None)
        if runtime is not None and runtime.transport_ready and not runtime.ready.is_set():
            # An explicit assessment may recover a failed startup projection;
            # no background timer repeatedly reads application state.
            await runtime.sync_notified(refresh=True, recover=True)
        self.guardian.require_new_entry()
        target, spec = request.context, request.spec
        activation = getattr(self.guardian, "admission_activation", None)
        if activation is not None:
            await activation.ensure_current(target)
            await activation.check_entry_phase(spec)
        require(self.guardian.account is not None and self.guardian.market is not None,
                "ENTRY_INPUTS_UNAVAILABLE", "Independent Account and Market services are required.")
        policy = (OptionEntryPolicyEvidence.model_validate((await self.policies.policy(request)).model_dump(mode="json"))
                  if request.model_policy is not None else None)
        schedule = spec.entry_policy.schedule
        calendar = await self.guardian.market.calendar(OptionMarketCalendarQuery(
            **(dict(close_buffer_seconds=schedule.close_buffer_minutes*60, broker_buffer_seconds=schedule.close_buffer_minutes*60, entry_buffer_seconds=60) if schedule else {}), context=target, legs=spec.legs,
            bindings=spec.bindings, trade_date=entry_day(spec, datetime.now(timezone.utc), review=request.assessment_phase == "PLAN_REVIEW")))
        if schedule and request.assessment_phase == 'PLAN_REVIEW':
            # Only authoritative closed days can be skipped. The eventual ENTRY
            # phase still reads today's calendar and all live evidence anew.
            while (set(calendar.reason_codes) == {'MARKET_CLOSED'} or not calendar.reason_codes and datetime.now(timezone.utc) >= entry_window(spec,calendar.query.trade_date)[1]) and calendar.query.trade_date < schedule.valid_to:
                next_day = (date.fromisoformat(calendar.query.trade_date)+timedelta(days=1)).isoformat()
                calendar = await self.guardian.market.calendar(OptionMarketCalendarQuery(
                    context=target,legs=spec.legs,bindings=spec.bindings,trade_date=next_day,
                    close_buffer_seconds=schedule.close_buffer_minutes*60,broker_buffer_seconds=schedule.close_buffer_minutes*60,entry_buffer_seconds=60))
        closed_bars=None
        if spec.entry_policy.closed_bar_trigger is not None and request.assessment_phase=='ENTRY':
            from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery
            trigger=spec.entry_policy.closed_bar_trigger
            end=datetime.now(timezone.utc)
            window=timedelta(minutes=int(trigger.timeframe.removesuffix('Min'))*(trigger.confirmation_bars+2))
            closed_bars=await self.guardian.market.underlying_history(UnderlyingHistoryQuery(context=target,
                underlying=spec.legs[0].contract.underlying,time_from=utc_string(end-window),time_to=utc_string(end),timeframe=trigger.timeframe))
        model, account = None, None
        if request.model_policy is not None:
            from .options_model_entry import collect_model_inputs, calculate_model_evidence
            inputs = await collect_model_inputs(self, request)
            # Native qualification has finished. Numerical calculation and an
            # independent fresh Account read need not consume quote TTL serially.
            # Await both even on failure; no refresh is left running after return.
            results = await asyncio.gather(calculate_model_evidence(inputs, request, policy),
                self.guardian.account.snapshot(target, refresh=True), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            model, account = results
            if utc_datetime(inputs.expires_at) <= datetime.now(timezone.utc):
                # A slow Account collection must not make the model's earlier
                # quote executable. Acquire and calculate fresh complete model
                # inputs once; never relabel the original source timestamps.
                inputs = await collect_model_inputs(self, request)
                model = await calculate_model_evidence(inputs, request, policy)
            market = model.inputs.market
        else:
            # Qualification has finished. Independent native reads must overlap:
            # serial collection was spending almost all of the funds' five-second
            # validity before the exact opening command reached Orders.
            query = OptionMarketQuery(context=target, legs=spec.legs, bindings=spec.bindings,
                purpose="ENTRY", max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
            results = await asyncio.gather(self.guardian.account.snapshot(target, refresh=True),
                self.guardian.market.snapshot(query), self.policies.policy(request), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            account, market, policy = results
            policy = OptionEntryPolicyEvidence.model_validate(policy.model_dump(mode="json"))
            if utc_datetime(market.expires_at) <= datetime.now(timezone.utc):
                # Finish any quote reacquisition before the final funds read;
                # otherwise that slow quote can consume the renewed funds TTL.
                market = await self.guardian.market.snapshot(query)
            if (datetime.now(timezone.utc)-utc_datetime(account.observation.as_of)).total_seconds()*1000 >= min(5000, spec.risk_policy.account_snapshot_max_age_ms):
                # Reacquire genuinely expired funds. An arbitrary two-second
                # threshold was spending a still-current fee cohort on another
                # complete Account download. Claim/send independently refresh
                # funds again; the saved Account validity is unchanged.
                account = await self.guardian.account.snapshot(target, refresh=True)
        underlying = None
        if spec.entry_policy.underlying_trigger is not None or spec.entry_policy.closed_bar_trigger is not None:
            from ati_shared_sdk.common.options.underlying_market import UnderlyingScope
            underlying = await self.guardian.market.underlying_snapshot(UnderlyingScope(context=target, underlying=spec.legs[0].contract.underlying))
        # A cold calendar read warmed qualification before slow native Account
        # acquisition. Refresh expired calendar evidence once, in the same day
        # and scope, before assessing; no timestamp or validity is extended.
        if utc_datetime(calendar.expires_at) <= datetime.now(timezone.utc):
            calendar = await self.guardian.market.calendar(calendar.query)
        if account is None:
            account = await self.guardian.account.snapshot(target, refresh=True)
        if request.model_policy is None:
            # Calendar/underlying reads may consume the initial cohort's TTL.
            # Join the bounded refresh immediately before assessment; retain all
            # original source clocks and let assessment reject any remaining
            # stale calendar, underlying, quote, funds or fee evidence.
            account, market, policy = await refresh_quote_cohort(self, request, query, account, market, policy)
        self.guardian.require_new_entry()
        now = datetime.now(timezone.utc)
        try:
            metrics = assess_entry(request, account, market, calendar, policy, now=now,model=model,underlying=underlying,closed_bars=closed_bars)
        except OptionDomainError as exc:
            logging.getLogger(__name__).warning(
                'Option entry inputs refused code=%s detail=%s policy_as_of=%s policy_expires=%s evaluated_at=%s',
                exc.code, str(exc), policy.as_of, policy.expires_at, utc_string(now))
            detailed=entry_account_refusal(exc,account,target)
            if detailed is exc:
                raise
            raise detailed from exc
        expiry = entry_evidence_expiry(request, account, market, calendar, policy,model,underlying,closed_bars)
        wire = dict(request=request.model_dump(mode="json"), account=account.model_dump(mode="json"), market=market.model_dump(mode="json"),
            calendar=calendar.model_dump(mode="json"), policy=policy.model_dump(mode="json"), metrics=metrics.model_dump(mode="json"),
            evaluated_at=utc_string(now), expires_at=utc_string(expiry))
        if underlying is not None: wire["underlying"] = underlying.model_dump(mode="json")
        if closed_bars is not None:wire['closed_bars']=closed_bars.model_dump(mode='json')
        if model is not None:
            wire["model"]=model.model_dump(mode="json")
        return OptionEntryEvidence.model_validate({**wire, "evidence_hash": digest(wire)})

    async def evaluate(self, request):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        require(request.replacement is None, "ENTRY_REPLACEMENT_PROOF_REQUIRED", "Replacement terms are derived by Risk from Orders reconciliation.")
        try:
            evidence = await self.evidence(request)
            await self.repository.exposure.evaluate_requirements(evidence.account, evidence.metrics)
            return OptionEntryDecision(request_hash=digest(request.model_dump(mode="json")), allowed=True, reasons=[], evidence=evidence)
        except OptionDomainError as exc:
            logging.getLogger(__name__).warning("Option entry assessment blocked: %s: %s", exc.code, str(exc))
            return OptionEntryDecision(request_hash=digest(request.model_dump(mode="json")), allowed=False, reasons=refusal_reasons(exc), evidence=None)

    async def retire_expired_unsent(self, request):
        request=OptionEntryRequest.model_validate(request.model_dump(mode='json'))
        identity=self.repository.session_id(request.context,request.round_id)
        details=await self.repository.get(identity,request.context)
        require(details.entry_authorization is not None
            and details.entry_authorization.risk_evidence.request==request,
            'UNSENT_CANCELLATION_INVALID','Retirement must name the exact original prepared entry.')
        command=details.entry_authorization.command
        proof=await self.guardian._orders().retire_expired_unsent(command)
        await self.repository.retire_expired_unsent(proof)
        return proof

