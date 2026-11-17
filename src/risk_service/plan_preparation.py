"""Independent fixed-plan review without an entry permit or market assertion."""
from datetime import datetime, timezone
import asyncio
import logging
from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import digest, utc_string, utc_datetime
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.plan_preparation import assess_preparation, PlanPreparationDecision, PlanPreparationEvidence
from ati_shared_sdk.common.options.schedule import entry_day


async def review_preparation(service, raw):
    request=OptionEntryRequest.model_validate(raw.model_dump(mode='json'))
    spec,target=request.spec,request.context
    try:
        # Preparation carries no execution authority. The Guardian gate is
        # enforced again by actual entry evaluation, reservation and dispatch.
        require(request.assessment_phase == 'PLAN_REVIEW' and request.replacement is None,
            'PLAN_PREPARATION_SCOPE_INVALID', 'Only a fixed read-only plan can be prepared.')
        # Read-only review does not require activation or entry readiness.
        schedule=spec.entry_policy.schedule
        calendar=await service.guardian.market.calendar(OptionMarketCalendarQuery(context=target,legs=spec.legs,bindings=spec.bindings,
            trade_date=entry_day(spec,datetime.now(timezone.utc),review=True),
            **(dict(close_buffer_seconds=schedule.close_buffer_minutes*60,broker_buffer_seconds=schedule.close_buffer_minutes*60,entry_buffer_seconds=60) if schedule else {})))
        capabilities=dataclass_to_payload(await service.guardian.market.capabilities(target))
        # Collect the independent account and native cost sources as one
        # cohort. Serial collection ages either the account's three-second
        # observation or the what-if's five-second observation. The adapter
        # still serializes its native callbacks; no clock is renewed locally.
        account,policy=await asyncio.gather(
            service.guardian.account.snapshot(target,refresh=True),
            service.policies.policy(request))
        # Slow activity collection must not expire an earlier metadata read.
        # One bounded native refresh retains the provider's clocks and scope.
        if utc_datetime(calendar.expires_at)<=datetime.now(timezone.utc):
            calendar=await service.guardian.market.calendar(calendar.query)
        if utc_datetime(capabilities['expires_at'])<=datetime.now(timezone.utc):
            capabilities=dataclass_to_payload(await service.guardian.market.capabilities(target))
        # The native source lock can let cost reads finish after the account
        # source in the concurrent cohort. One actual account reread is allowed
        # when the configured bound was consumed; never relabel the old source
        # or relax either the configured bound or native five-second gate.
        if isinstance(account,AccountEvidenceSnapshot):
            at=datetime.now(timezone.utc)
            source_times=(account.observation.as_of,account.ownership.as_of,
                *(position.broker_as_of for position in account.observation.positions))
            if any((at-utc_datetime(value)).total_seconds()*1000>spec.risk_policy.account_snapshot_max_age_ms
                    for value in source_times):
                account=await service.guardian.account.snapshot(target,refresh=True)
        # Preparation has no executable quote. It still needs the same bounded
        # Account/native-cost cohort as entry: refreshing only Account can age
        # an earlier what-if beyond its original five-second source window.
        # Reuse actual source reacquisition; never renew the retained clocks.
        from .options_entry_service import refresh_quote_cohort
        account,_,policy=await refresh_quote_cohort(service,request,None,account,None,policy)
        now=datetime.now(timezone.utc)
        metrics=assess_preparation(request,account,calendar,policy,capabilities,now=now)
        await service.repository.exposure.evaluate_requirements(account,metrics)
        body=dict(request=request.model_dump(mode='json'),account=account.model_dump(mode='json'),calendar=calendar.model_dump(mode='json'),
            policy=policy.model_dump(mode='json'),capabilities=capabilities,metrics=metrics.model_dump(mode='json'),evaluated_at=utc_string(now),
            execution_authority=False,pending_checks=['EXECUTABLE_QUOTES','CURRENT_GREEKS','ENTRY_TRIGGERS','CURRENT_FUNDING','GUARDIAN_AND_WRITER'])
        evidence=PlanPreparationEvidence.model_validate(dict(**body,evidence_hash=digest(body)))
        return PlanPreparationDecision(request_hash=digest(request.model_dump(mode='json')),prepared=True,reasons=[],evidence=evidence)
    except OptionDomainError as exc:
        # Keep the native refusal reason on the owning service. The public
        # decision remains a code-only read result with no authority.
        logging.getLogger(__name__).warning('Native plan preparation refused code=%s reason=%s', exc.code, exc.message)
        return PlanPreparationDecision(request_hash=digest(request.model_dump(mode='json')),prepared=False,reasons=[exc.code],evidence=None)
