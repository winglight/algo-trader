"""One-night, explicitly approved carry; missing review retains the daily exit."""
import asyncio
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal
from ati_shared_sdk.common.options.canonical import digest,utc_string,utc_datetime,decimal_string,decimal_value as D
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.valuation import OptionValuationRequest,value_option
from ati_shared_sdk.common.options.schedule import ny_date
from ati_shared_sdk.common.options.economics import quote_value


def inventory_hash(details):
    return digest([leg.model_dump(mode='json') for leg in details.session.actual_legs])


def exit_hash(details):
    return digest((details.exit_policy_override or details.spec.exit_policy).model_dump(mode='json'))


def carry_revocation_reason(details, now):
    approval = details.overnight_approval
    if not approval or approval.get('revoked'): return None
    if inventory_hash(details) != approval['inventory_hash'] or exit_hash(details) != approval['exit_policy_hash']:
        return 'OVERNIGHT_HOLDING_CHANGED'
    # A stopped input worker must not leave an old intraday approval valid at
    # the close. Once the closing checkpoint was fresh, retain the one-night
    # approval across the closed session; no overnight quote is fabricated.
    last = utc_datetime(approval.get('last_checked_at', approval['approved_at']))
    due = utc_datetime(approval['default_due_at'])
    if now >= due and (not due-timedelta(seconds=90) <= last <= due):
        return 'OVERNIGHT_REVIEW_STALE'
    return None


def stress_rows(spec,evidence,next_at,current):
    s=spec.entry_policy.schedule;inputs=evidence.model_inputs
    spot=(D(inputs.underlying_quote.bid)+D(inputs.underlying_quote.ask))/2
    quotes={q.contract_id:q for q in evidence.market.quotes};bases={v.contract.contract_id:v for v in inputs.valuations}
    rows=[]
    for shock in (-D(s.stress_spot_percent),Decimal(0),D(s.stress_spot_percent)):
        for iv in (-D(s.stress_iv_points),D(s.stress_iv_points)):
            price=spot*(1+shock/100);total=Decimal(0)
            for leg in spec.legs:
                base=bases[leg.contract.contract_id];quote=quotes[leg.contract.contract_id]
                request=OptionValuationRequest.model_validate({**base.model_dump(mode='json'),'target_at':next_at,
                    'underlying_price':decimal_string(price),'sigma':decimal_string(max(Decimal('0.01'),D(base.sigma)+iv/100)),'compute_greeks':False})
                result=value_option(request)
                require(result.convergence=='CONVERGED' and not result.reason_codes,'OVERNIGHT_MODEL_UNAVAILABLE','All stress legs must converge.')
                penalty=(D(quote.ask)-D(quote.bid))*Decimal('0.75')
                liquidation=max(Decimal(0),D(result.fair_price)+(-penalty if leg.ratio>0 else penalty))
                total+=leg.ratio*liquidation
            extra=(total-current)*spec.groups*spec.legs[0].contract.multiplier
            rows.append(dict(spot_shock_percent=decimal_string(shock),iv_shift_points=decimal_string(iv),
                underlying_price=decimal_string(price),liquidation_value=decimal_string(total),extra_pnl_cash=decimal_string(extra)))
    return rows


async def review(guardian,details):
    spec=details.spec;s=spec.entry_policy.schedule;target=details.session.execution_target
    require(s is not None and (details.exit_policy_override or spec.exit_policy).overnight=='REVIEW_DAILY','OVERNIGHT_NOT_ENABLED','This plan requires an explicit daily carry policy.')
    require(details.session.status=='ARMED' and not details.active_close_intent_id and not details.recovery,
        'OVERNIGHT_HOLDING_INVALID','Only an open reconciled holding can request carry.')
    require({v.leg_id:v.signed_contracts for v in details.session.actual_legs}=={v.leg_id:v.ratio*spec.groups for v in spec.legs},
        'OVERNIGHT_HOLDING_INVALID','Every leg must match the confirmed actual groups.')
    now=datetime.now(timezone.utc);day=ny_date(now)
    today=await guardian.market.calendar(OptionMarketCalendarQuery(context=target,legs=spec.legs,bindings=spec.bindings,
        trade_date=day,close_buffer_seconds=s.close_buffer_minutes*60,broker_buffer_seconds=s.close_buffer_minutes*60))
    require(not today.reason_codes and today.due_at is not None and now<utc_datetime(today.due_at)
        and all(utc_datetime(v['session_open_at'])<=now for v in today.calendar['sessions']),
        'OVERNIGHT_REVIEW_WINDOW_CLOSED','Carry needs the current open session before its protective deadline.')
    following=None
    for offset in range(1,11):
        next_day=(date.fromisoformat(day)+timedelta(days=offset)).isoformat()
        if next_day>s.valid_to:break
        candidate=await guardian.market.calendar(OptionMarketCalendarQuery(context=target,legs=spec.legs,bindings=spec.bindings,
            trade_date=next_day,close_buffer_seconds=s.close_buffer_minutes*60,broker_buffer_seconds=s.close_buffer_minutes*60))
        if candidate.reason_codes:
            require(set(candidate.reason_codes) <= {'MARKET_CLOSED','CALENDAR_SESSION_CLOSED','NO_TRADING_SESSION','SESSION_CLOSED','NON_TRADING_DAY'}, 'OVERNIGHT_NEXT_SESSION_UNAVAILABLE', 'Next native calendar is unavailable; closed days may be skipped but unknown sessions may not.')
        if not candidate.reason_codes and candidate.due_at:
            following=candidate;break
    require(following is not None,'OVERNIGHT_NEXT_SESSION_UNAVAILABLE','No verified next session remains within validity.')
    next_at=max(v['session_open_at'] for v in following.calendar['sessions'])
    require(utc_datetime(next_at)+timedelta(minutes=15)<utc_datetime(spec.exit_policy.due_at),
        'OVERNIGHT_HOLD_DEADLINE','Next session exceeds the absolute holding buffer.')
    require(spec.valuation_scenario is None or not spec.valuation_scenario.opinion_enabled
        or utc_datetime(spec.valuation_scenario.target_at)>utc_datetime(next_at),'TARGET_EXPIRED','The fixed opinion does not cover the next session.')
    evidence=await guardian.market.model_inputs(OptionModelInputQuery(context=target,legs=spec.legs,bindings=spec.bindings,purpose='PROTECTION',
        max_age_ms=spec.entry_policy.max_quote_age_ms,max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,groups=spec.groups,
        risk_budget_cash=s.stress_budget_cash))
    quoted=quote_value(spec.legs,evidence.market.quotes,now=utc_datetime(evidence.observed_at),purpose='LIQUIDATION',
        max_age_ms=spec.entry_policy.max_quote_age_ms,max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        allowed_sources=frozenset({(target.broker,evidence.market.feed)}), execution_target=target)
    require(quoted.value is not None and not quoted.reasons,'OVERNIGHT_QUOTE_UNAVAILABLE','Carry needs executable liquidation quotes.')
    rows=await asyncio.to_thread(stress_rows,spec,evidence,next_at,quoted.value)
    from ati_shared_sdk.common.options.protection import opening_premium
    premium=opening_premium(spec,details.orders_evidence)
    authority=details.entry_authorization
    fees=authority.risk_evidence.metrics.total_fee_bound_cash if authority and authority.risk_evidence else None
    for item in rows:
        item['total_pnl_cash']=(decimal_string((D(item['liquidation_value'])-D(premium))*spec.groups*spec.legs[0].contract.multiplier-D(fees))
            if premium is not None and fees is not None else None)
    worst=min(D(v['extra_pnl_cash']) for v in rows)
    require(datetime.now(timezone.utc) < utc_datetime(evidence.expires_at),
        'OVERNIGHT_MODEL_EXPIRED', 'Stress computation must finish within its original input evidence validity.')
    report=dict(from_day=day,next_day=following.query.trade_date,next_open_at=next_at,
        default_due_at=today.due_at,approved_due_at=utc_string(min(utc_datetime(following.due_at),utc_datetime(spec.exit_policy.due_at))),
        plan_hash=details.session.plan_hash,exit_policy_hash=exit_hash(details),inventory_hash=inventory_hash(details),
        model_evidence=evidence.model_dump(mode='json'),calendar_evidence=following.model_dump(mode='json'),
        rows=rows,worst_extra_pnl_cash=decimal_string(worst),allowed=-worst<=D(s.stress_budget_cash),
        entry_signed_premium=premium,total_fee_bound_cash=fees,
        worst_total_pnl_cash=min((v['total_pnl_cash'] for v in rows if v['total_pnl_cash'] is not None),key=D,default=None),
        reasons=[] if -worst<=D(s.stress_budget_cash) else ['OVERNIGHT_STRESS_BUDGET_EXCEEDED'],
        checked_at=evidence.observed_at,
        expires_at=utc_string(min(datetime.now(timezone.utc)+timedelta(seconds=30),utc_datetime(today.due_at))),approved=False)
    report['review_hash']=digest(report)
    return await guardian.repository.retain_overnight_review(details,report)
