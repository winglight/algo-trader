"""Owner-scoped research-to-execution facts. Reads never query a broker or run AI."""
from collections import Counter, defaultdict
from datetime import date,timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import digest, decimal_string, utc_string, utc_datetime
from ati_shared_sdk.common.options.errors import require, OptionDomainError
from .events import round_summary
from .repository import checked, row


class FunnelQuery(EvidenceModel):
    trade_date: date
    environment: Literal['PAPER', 'LIVE'] = 'PAPER'
    scope_id: Identifier = 'daily'

    @field_validator('trade_date', mode='before')
    @classmethod
    def parse_date(cls,value):
        return date.fromisoformat(value) if isinstance(value,str) else value


class ResearchCombination(EvidenceModel):
    decision_basis: str | None = Field(default=None,max_length=2000)
    alternatives_considered: list[str] = Field(default_factory=list,max_length=30)
    selection_id: Identifier
    template_id: Identifier
    name: str = Field(min_length=1, max_length=500)
    category: Literal['NORMAL_SCREENED', 'TEMPLATE_CONSTRUCTED', 'AI_RECOMMENDED', 'UNCLASSIFIED']
    source_hash: str = Field(pattern='^[0-9a-f]{64}$')


class TemplateDecision(EvidenceModel):
    template_id: Identifier
    outcome: Literal['SELECTED','NO_QUALIFYING_RESULT','REJECTED','NOT_RESEARCHED']
    reason: str = Field(min_length=1,max_length=2000)


class SaveFunnelScope(FunnelQuery):
    template_decisions: list[TemplateDecision] = Field(default_factory=list,max_length=100)
    expected_templates: list[Identifier] = Field(min_length=1, max_length=100)
    combinations: list[ResearchCombination] = Field(max_length=5000)
    source_reference: str = Field(min_length=1, max_length=1000)
    source_complete: bool

    @model_validator(mode='after')
    def unique(self):
        require(len(set(self.expected_templates)) == len(self.expected_templates), 'FUNNEL_SCOPE_INVALID', 'Expected templates must be unique.')
        ids = [x.selection_id for x in self.combinations]
        require(len(set(ids)) == len(ids), 'FUNNEL_SCOPE_INVALID', 'Count each research selection once.')
        require(all(x.template_id in self.expected_templates for x in self.combinations), 'FUNNEL_SCOPE_INVALID', 'Every selection needs a declared expected template.')
        return self


def scope_key(query):
    return digest([str(query.trade_date), query.environment, query.scope_id])


async def latest_event(repository, subject, kind, identity, session=None):
    async def read(s):
        saved = await row(s, """SELECT payload,payload_hash FROM option_local_event
            WHERE subject=:subject AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))=:kind
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id'))=:id ORDER BY sequence DESC LIMIT 1""",
            dict(subject=subject, kind=kind, id=identity))
        return checked(saved['payload'], saved['payload_hash']) if saved else None
    if session is not None:
        return await read(session)
    async with repository.sessions() as s:
        return await read(s)


async def save_scope(repository, subject, request, command_id):
    body = request.model_dump(mode='json')
    identity = scope_key(request)
    async with repository.sessions() as session:
        # Same subject cursor lock as append: serialize idempotency and revision.
        await session.execute("INSERT INTO option_local_event_cursor(subject,sequence) VALUES (:subject,0) ON DUPLICATE KEY UPDATE subject=subject", dict(subject=subject))
        await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject FOR UPDATE', dict(subject=subject))
        prior = await row(session, """SELECT payload,payload_hash FROM option_local_event WHERE subject=:subject
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))='analysis.scope'
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.causation_command_id'))=:key LIMIT 1""", dict(subject=subject,key=command_id))
        if prior:
            event = checked(prior['payload'],prior['payload_hash'])
            require(event['aggregate_id']==identity and event['payload']['scope']==body, 'IDEMPOTENCY_CONFLICT', 'Research scope command differs.')
            return event
        previous = await latest_event(repository,subject,'analysis.scope',identity,session)
        from .funnel_snapshots import invalidate_scope
        await invalidate_scope(session,subject,request)
        return await repository.events.append(session,subject=subject,aggregate_type='OptionsAnalysisScope',aggregate_id=identity,
            aggregate_version=previous['aggregate_version']+1 if previous else 1,target=None,event_type='analysis.scope',command_id=command_id,
            payload=dict(scope=body,authority='RESEARCH_OBSERVATION_ONLY',execution_authority=False))


def selected_algorithm(spec):
    from ati_shared_sdk.common.options.plan_profiles import execution_algorithm
    return execution_algorithm(spec)


def quote_decomposition(entry_quote,exit_quote,quantity,multiplier,direction,actual_change):
    if not entry_quote or not exit_quote or actual_change is None:
        return None
    if any(q.get('bid') is None or q.get('ask') is None or not Decimal(0)<=Decimal(q['bid'])<=Decimal(q['ask']) for q in (entry_quote,exit_quote)):
        return None
    entry_mid=(Decimal(entry_quote['bid'])+Decimal(entry_quote['ask']))/2
    exit_mid=(Decimal(exit_quote['bid'])+Decimal(exit_quote['ask']))/2
    move=(exit_mid-entry_mid)*quantity*multiplier*direction
    return dict(entry_mid=decimal_string(entry_mid),exit_mid=decimal_string(exit_mid),
        snapshot_mid_move_cash=decimal_string(move),fill_snapshot_residual_cash=decimal_string(actual_change-move),
        basis='RETAINED_SNAPSHOTS_AND_ROUNDED_FILL_AVERAGES',
        limitation='Snapshot/fill times differ. Residual is not proven spread or slippage; this is not a causal strategy/entry/exit verdict.')


def pnl_facts(retained, performance):
    """Exact cash facts and observed exit reasons, never invented counterfactuals."""
    if not performance or not performance.get('projection_current'):
        return dict(state='EVIDENCE_PENDING', hypotheses=[], missing=['CURRENT_FINANCIAL_PROJECTION'])
    summary = round_summary(retained)
    close_reason = (summary.get('protection_observation') or {}).get('close_reason')
    entry_evidence = (((retained.get('preparation') or {}).get('protection') or {}).get('entry_authorization') or {}).get('risk_evidence') or {}
    entry_quotes = {q['contract_id']:q for q in (entry_evidence.get('market') or {}).get('quotes',[])}
    exit_quotes = {q['contract_id']:q for q in ((retained.get('protection') or {}).get('market_evidence') or {}).get('quotes',[])}
    snapshot_comparison = None
    if entry_quotes and entry_evidence.get('evaluated_at'):
        # Reuse the shared historical valuation, not a report-specific Risk
        # evaluator. Source clocks and the original evaluation time are kept.
        from ati_shared_sdk.common.options.economics import quote_value
        from ati_shared_sdk.common.options.models import EconomicLeg,Quote,ExecutionTarget
        spec = retained['entry_request']['spec']
        try:
            target = ExecutionTarget.model_validate(retained['entry_request']['context'])
            market = entry_evidence['market']
            value = quote_value([EconomicLeg.model_validate(x) for x in spec['legs']],
                [Quote.model_validate(x) for x in market['quotes']],now=utc_datetime(entry_evidence['evaluated_at']),purpose='LIQUIDATION',
                max_age_ms=spec['entry_policy']['max_quote_age_ms'],max_leg_skew_ms=spec['entry_policy']['max_leg_skew_ms'],
                allowed_sources=frozenset({(target.broker,market['feed'])}),execution_target=target)
            snapshot_comparison=dict(liquidation_reference=decimal_string(value.value) if value.value is not None else None,
                initial_stop_value=spec['exit_policy']['initial_stop_value'],entry_signed_limit=spec['order_policy']['entry_signed_limit'],
                reference_not_above_initial_stop=(value.value<=Decimal(spec['exit_policy']['initial_stop_value'])) if value.value is not None and not value.reasons else None,
                reasons=list(value.reasons),warnings=list(value.warnings),evaluated_at=entry_evidence['evaluated_at'],
                basis='ORIGINAL_ENTRY_SNAPSHOT_SHARED_LIQUIDATION_VALUATION_NOT_AN_EXIT_DECISION')
        except (ValueError,KeyError,OptionDomainError):
            snapshot_comparison=dict(liquidation_reference=None,reasons=['HISTORICAL_LIQUIDATION_COMPARISON_UNAVAILABLE'])
    facts = []
    for leg in performance.get('trade_legs',[]):
        quantity = leg['opened_contracts']
        matched = quantity > 0 and quantity == leg['closed_contracts'] and leg.get('entry_average') is not None and leg.get('exit_average') is not None
        frozen = next((x for x in retained['entry_request']['spec']['legs'] if x['leg_id']==leg['leg_id']),None)
        change = ((Decimal(leg['exit_average'])-Decimal(leg['entry_average']))*quantity*leg['contract']['multiplier']*(1 if frozen['ratio']>0 else -1)) if matched and frozen else None
        source = dict(entry=entry_quotes.get(leg['contract']['contract_id']),exit=exit_quotes.get(leg['contract']['contract_id']))
        facts.append(dict(**leg, price_move_cash=decimal_string(change) if change is not None else None,
            price_move_basis='DISPLAY_AVERAGE_ROUNDED' if change is not None else None,quote_comparison=source,
            decomposition=quote_decomposition(source['entry'],source['exit'],quantity,leg['contract']['multiplier'],1 if frozen and frozen['ratio']>0 else -1,change)))
    return dict(state='OBSERVED',gross_pnl=performance.get('gross_pnl'),net_pnl=performance.get('net_pnl'),
        source_as_of=performance.get('projection_source_as_of'),source_error=performance.get('projection_source_error'),quality_reasons=performance.get('quality_reasons',[]),
        fees_cash=performance.get('fees_cash'),fees_status=performance.get('fees_status'),fee_basis=performance.get('fee_basis'),
        entry_cashflow=performance.get('entry_cashflow'),exit_cashflow=performance.get('exit_cashflow'),
        opened_at=performance.get('opened_at'),closed_at=performance.get('closed_at'),holding_minutes=performance.get('holding_minutes'),
        exit_reason=close_reason,manual_controls=performance.get('manual_interventions',[]),legs=facts,entry_snapshot_comparison=snapshot_comparison,
        hypotheses=[],missing=['CAUSAL_STRATEGY_ASSESSMENT','ALIGNED_UNDERLYING_IV_PATH','EXECUTABLE_QUOTE_PATH','COUNTERFACTUAL_ENTRY_EXIT_REPLAY'],
        conclusion='Cash loss alone does not establish a wrong strategy, entry time or exit decision.')


def assemble_funnel(query, scope, baskets, plans, rounds, projections, grants, *, as_of):
    by_selection = {b['origin']['selection']['selection_id']:b for b in baskets if b.get('origin')}
    by_basket = {b['basket_id']:b for b in baskets}
    rs, ps, gs = defaultdict(list), defaultdict(list), defaultdict(list)
    for r in rounds: rs[r['basket_id']].append(r)
    for p in plans:
        if p['spec'].get('execution_target',{}).get('environment',query.environment)==query.environment:
            ps[p['basket_id']].append(p)
    for g in grants:
        if g['grant'].get('execution_target',{}).get('environment',query.environment)==query.environment:
            gs[g['grant']['basket_id']].append(g)
    source = scope['payload']['scope'] if scope else None
    definitions = source['combinations'] if source else [dict(selection_id=k,template_id='UNKNOWN',name=None,category='UNCLASSIFIED',source_hash=v['origin']['selection']['content_hash']) for k,v in by_selection.items()]
    items = []
    for definition in definitions:
        b = by_selection.get(definition['selection_id'])
        require(not b or definition['source_hash']==b['origin']['selection']['content_hash'],
            'FUNNEL_SOURCE_CHANGED','The recorded research selection hash differs from the imported source.')
        bid = b['basket_id'] if b else None
        attempts = rs[bid]
        # A confirmed plan on another day is not today's confirmed plan.
        confirmed = [p for p in ps[bid] if plan_applies(p['spec'], str(query.trade_date))]
        latest_plan=max(confirmed,key=lambda p:p.get('version',p['spec'].get('plan_version',0))) if confirmed else None
        latest_enabled=bool(latest_plan and (any(r['entry_request']['spec'].get('plan_version')==latest_plan.get('version',latest_plan['spec'].get('plan_version')) for r in attempts)
            or any(g.get('plan_id')==latest_plan.get('plan_id') and g.get('plan_id') is not None for g in gs[bid])))
        enabled = bool(attempts or gs[bid])
        algorithm=selected_algorithm(latest_plan['spec']) if latest_plan else None
        confirmed_choice=bool(algorithm and algorithm['selected'])
        draft=(b or {}).get('_analysis_draft') or {}
        draft_spec=draft.get('spec') or {}
        same_day_draft=bool(draft_spec and plan_applies(draft_spec,str(query.trade_date))
            and draft_spec.get('execution_target',{}).get('environment',query.environment)==query.environment)
        chosen=selected_algorithm(draft_spec)['selected'] if same_day_draft else confirmed_choice
        observations = []
        financial = []
        opened = closed = False
        unknown_opening = False
        for r in attempts:
            projection = projections.get(r['round_id'])
            current = projection is not None and projection.get('round_version')==r['resource_version']
            if projection:
                projection = {**projection,'projection_current':current}
            financial_unknown = bool(r.get('preparation') and not current)
            unknown_opening |= financial_unknown
            actual_open = bool(current and projection.get('opened_at') and projection.get('fill_count',0)>0)
            actual_close = bool(actual_open and projection.get('realized') and projection.get('reconciliation_complete'))
            opened |= actual_open
            closed |= actual_close
            summary = round_summary(r)
            reason_codes = set(r.get('reasons') or [])
            reason_codes.update((r.get('last_decision') or {}).get('reasons') or [])
            history=r.get('_analysis_reason_events',[])
            reason_codes.update(code for event in history for code in event['reason_codes'])
            error = (summary.get('local_observation') or {}).get('last_error')
            if error: reason_codes.add(error)
            observations.append(dict(round_id=r['round_id'],state=r['state'],reason_codes=sorted(reason_codes),
                opened=actual_open,closed=actual_close,financial_current=current,financial_unknown=financial_unknown,
                reason_history=history,
                entry_trigger=r['entry_request']['spec']['entry_policy'].get('trigger'),
                start_mode=r.get('grant',{}).get('mode'),
                algorithm=selected_algorithm(r['entry_request']['spec']),exit_reason=(summary.get('protection_observation') or {}).get('close_reason')))
            if actual_open:
                financial.append(dict(round_id=r['round_id'],**pnl_facts(r,projection)))
        closed=bool(opened and not unknown_opening and all(not r['opened'] or r['closed'] for r in observations))
        stage = 'NOT_IMPORTED' if not b else 'PLAN_UNCONFIRMED' if not confirmed else 'NOT_ENABLED' if not enabled else 'EXECUTION_UNKNOWN' if not opened and unknown_opening else 'NO_OPENING_FILL' if not opened else 'POSITION_NOT_CLOSED' if not closed else 'CLOSED'
        items.append(dict(**definition,basket_id=bid,basket_status=b['status'] if b else None,
            research_view=b['origin']['selection'].get('view') if b else None,
            research_parameters=b['origin']['selection'].get('parameters') if b else None,
            strategy_id=b['origin']['selection'].get('strategy_id') if b else None,
            structure=b['origin']['selection'].get('structure') if b else None,
            underlyings=sorted({leg['contract']['underlying'] for leg in b['origin']['selection'].get('legs',[])}) if b else [],
            leg_summary=[dict(contract=leg['contract'],ratio=leg.get('ratio')) for leg in b['origin']['selection'].get('legs',[])] if b else definition.get('legs',[]),
            price_choice_reason=(latest_plan or {}).get('spec',{}).get('confirmation',{}).get('manual_override_reason'),
            entry_policy=(latest_plan or {}).get('spec',{}).get('entry_policy'),
            order_policy=(latest_plan or {}).get('spec',{}).get('order_policy'),
            imported=bool(b),confirmed=bool(confirmed),enabled=enabled,opened=opened,closed=closed,opening_unknown=unknown_opening,
            last_stage=stage,attempt_count=len(attempts),rounds=observations,pnl=financial,
            latest_plan_id=latest_plan.get('plan_id') if latest_plan else None,latest_plan_version=latest_plan.get('version',latest_plan['spec'].get('plan_version')) if latest_plan else None,
            latest_plan_enabled=latest_enabled,latest_plan_not_enabled=bool(latest_plan and not latest_enabled),
            algorithm_selected=chosen,confirmed_with_algorithm=confirmed_choice,
            algorithm_choice=draft.get('algorithm_selection') if same_day_draft else (latest_plan or {}).get('_algorithm_choice'),
            confirmed_without_algorithm=bool(latest_plan and not confirmed_choice),
            algorithms=list({digest(selected_algorithm(p['spec'])):selected_algorithm(p['spec']) for p in confirmed}.values()),
            evidence_gaps=['FINANCIAL_PROJECTION_MISSING_OR_STALE'] if unknown_opening else []))
    # Never pretend an unrecorded Studio scope has zero missing templates.
    expected = source['expected_templates'] if source else []
    generated = {x['template_id'] for x in items} if source else set()
    stages = []
    for key in ('imported','confirmed','enabled','opened','closed'):
        count = sum(x[key] for x in items)
        stages.append(dict(stage=key,count=count,unit='COMBINATIONS'))
    algorithm_stages=[]
    for stage,predicate in (
        ('algorithm_selected',lambda x:x['algorithm_selected']),
        ('confirmed_with_algorithm',lambda x:x['confirmed_with_algorithm']),
        ('enabled_with_algorithm',lambda x:x['enabled'] and x['latest_plan_enabled'] and x['confirmed_with_algorithm']),
        ('opened_with_algorithm',lambda x:any(r['opened'] and r['algorithm']['selected'] for r in x['rounds'])),
        ('closed_with_algorithm',lambda x:any(r['closed'] and r['algorithm']['selected'] for r in x['rounds']))):
        count=sum(predicate(x) for x in items)
        algorithm_stages.append(dict(stage=stage,count=count))
    algorithm_groups=[]
    for label in sorted({a['label'] for x in items for a in x['algorithms']}):
        subset=[x for x in items if any(a['label']==label for a in x['algorithms'])]
        profits=[p for x in subset for p in x['pnl'] if p.get('closed_at') and any(r['round_id']==p['round_id'] and r['algorithm']['label']==label for r in x['rounds'])]
        algorithm_groups.append(dict(algorithm=label,confirmed_combinations=len(subset),enabled=sum(x['enabled'] for x in subset),
            closed_rounds=len(profits),net_pnl=decimal_string(sum((Decimal(p['net_pnl']) for p in profits),Decimal(0))) if profits and all(p.get('net_pnl') is not None for p in profits) else None))
    categories = []
    for category in ('NORMAL_SCREENED','TEMPLATE_CONSTRUCTED','AI_RECOMMENDED','UNCLASSIFIED'):
        group = [x for x in items if x['category']==category]
        if not group: continue
        profits = [p for x in group for p in x['pnl'] if p.get('closed_at')]
        total = lambda key: decimal_string(sum((Decimal(x[key]) for x in profits),Decimal(0))) if profits and all(x.get(key) is not None for x in profits) and not any(x['evidence_gaps'] for x in group) else None
        categories.append(dict(category=category,combinations=len(group),opened=sum(x['opened'] for x in group),closed=sum(x['closed'] for x in group),gross_pnl=total('gross_pnl'),net_pnl=total('net_pnl'),fees_cash=total('fees_cash')))
    reason_counts = Counter(code for x in items if x['last_stage']=='NO_OPENING_FILL' for code in {code for r in x['rounds'] for code in r['reason_codes']})
    comparisons=[]
    for template in sorted({x['template_id'] for x in items if x['category']=='AI_RECOMMENDED'}):
        ai=[p for x in items if x['template_id']==template and x['category']=='AI_RECOMMENDED' for p in x['pnl'] if p.get('closed_at')]
        baseline=[p for x in items if x['template_id']==template and x['category']=='NORMAL_SCREENED' for p in x['pnl'] if p.get('closed_at')]
        total=lambda values,key: sum((Decimal(p[key]) for p in values),Decimal(0)) if values and all(p.get(key) is not None for p in values) else None
        av,bv=total(ai,'net_pnl'),total(baseline,'net_pnl')
        comparisons.append(dict(template_id=template,ai_closed_rounds=len(ai),baseline_closed_rounds=len(baseline),
            ai_net_pnl=decimal_string(av) if av is not None else None,baseline_net_pnl=decimal_string(bv) if bv is not None else None,
            observed_net_difference=decimal_string(av-bv) if av is not None and bv is not None else None,
            comparison_basis='DESCRIPTIVE_ONLY_DIFFERENT_TIMES_CONTRACTS_AND_SMALL_SAMPLES',performance_superiority_established=False))
    result = dict(schema='option.execution-funnel/v1',trade_date=str(query.trade_date),environment=query.environment,scope_id=query.scope_id,
        as_of=as_of,source_scope_recorded=source is not None,source_complete=source['source_complete'] if source else False,
        source_reference=source['source_reference'] if source else None,expected_template_count=len(expected) if source else None,
        generated_template_count=len(generated) if source else None,missing_templates=sorted(set(expected)-generated) if source else None,
        generated_combinations=len(items) if source else None,local_only_combinations=len(items) if not source else None,
        stages=stages,algorithm_stages=algorithm_stages,algorithm_groups=algorithm_groups,
        template_decisions=source.get('template_decisions',[]) if source else [],
        confirmed_without_algorithm=sum(x['confirmed_without_algorithm'] for x in items),
        algorithm_selection_sources=dict(Counter((x.get('algorithm_choice') or {}).get('source','UNRECORDED') for x in items if x['algorithm_selected'])),
        categories=categories,ai_comparisons=comparisons,items=items,attempts=sum(x['attempt_count'] for x in items),unknown_execution_combinations=sum(x['opening_unknown'] for x in items),
        latest_confirmed_not_enabled=sum(x['latest_plan_not_enabled'] for x in items),
        no_fill_blockers=[dict(code=k,combinations=v,basis='OBSERVED_BLOCKER_NOT_PROVEN_ROOT_CAUSE') for k,v in reason_counts.most_common()],
        evidence_gaps=[] if source and source['source_complete'] else ['STUDIO_RESEARCH_SCOPE_INCOMPLETE'],
        attribution_policy=dict(code='Counts, stage gaps, source reasons, actual cashflows and recorded exit triggers.',
            external_ai='Evidence-linked hypotheses only; strategy/entry/exit quality needs aligned market paths and counterfactual replay.',
            authority='ANALYSIS_ONLY_NO_TRADING_AUTHORITY'),execution_authority=False)
    calendars=[]
    for r in rounds:
        evidence=((((r.get('preparation') or {}).get('protection') or {}).get('entry_authorization') or {}).get('risk_evidence') or {})
        calendar=evidence.get('calendar') or {}
        if not calendar.get('reason_codes') and calendar.get('query',{}).get('trade_date')==str(query.trade_date):
            calendars.extend(s['session_close_at'] for s in calendar.get('calendar',{}).get('sessions',[]) if s.get('session_close_at'))
    close=max(calendars,key=utc_datetime) if calendars else None
    now=utc_datetime(as_of)
    ended=(close is not None and now>=utc_datetime(close)) or now.astimezone(ZoneInfo('America/New_York')).date()>query.trade_date
    result['session']=dict(status=('ENDED_WITH_GAPS' if any(x['last_stage']!='CLOSED' or x['evidence_gaps'] for x in items) or not result['source_complete'] or result['missing_templates'] else 'ENDED_COMPLETE') if ended else 'OPEN_OR_PREPARING',
        native_close_at=close,calendar_basis='RETAINED_NATIVE_ENTRY_CALENDARS' if close else 'TRADE_DATE_PASSED' if ended else 'UNKNOWN',
        gap_combinations=sum(x['last_stage']!='CLOSED' for x in items),carry_unfinished_tests_to_next_day=False)
    result['packet_hash'] = digest({k:v for k,v in result.items() if k!='as_of'})
    return result


def plan_applies(spec, day):
    policy = spec['entry_policy']
    schedule = policy.get('schedule')
    return schedule['valid_from'] <= day <= schedule['valid_to'] if schedule else policy['trade_date']==day


async def funnel_page(repository, subject, query):
    scope = await latest_event(repository,subject,'analysis.scope',scope_key(query))
    params = dict(subject=subject,day=str(query.trade_date),environment=query.environment)
    async with repository.sessions() as session:
        baskets = (await session.execute("""SELECT b.*,o.payload AS origin_payload,o.payload_hash AS origin_hash
            FROM option_local_basket b LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id
            WHERE b.subject=:subject AND JSON_UNQUOTE(JSON_EXTRACT(b.context,'$.environment'))=:environment""",params)).mappings().all()
        require(len(baskets)<=10000,'FUNNEL_SCOPE_TOO_LARGE','Narrow this report scope.')
        baskets = [dict(b,origin=checked(b['origin_payload'],b['origin_hash']) if b['origin_payload'] else None) for b in baskets]
        async def records(table):
            join, conditions = '', 'b.subject=:subject'
            if table == 'option_local_round':
                conditions += " AND x.trade_date=:day AND JSON_UNQUOTE(JSON_EXTRACT(x.payload,'$.entry_request.context.environment'))=:environment"
            elif table == 'option_local_grant':
                conditions += ' AND x.trade_date=:day'
            elif table == 'option_local_performance':
                join = ' JOIN option_local_round scoped ON scoped.round_id=x.round_id'
                conditions += " AND scoped.trade_date=:day AND JSON_UNQUOTE(JSON_EXTRACT(scoped.payload,'$.entry_request.context.environment'))=:environment"
            return (await session.execute(f"SELECT x.* FROM {table} x JOIN option_local_basket b ON b.basket_id=x.basket_id"+join+' WHERE '+conditions,params)).mappings().all()
        plans = [{**checked(x['payload'],x['payload_hash']),
            '_algorithm_choice':checked(x['reference_snapshot'],x['reference_snapshot_hash']).get('algorithm_selection') if x['reference_snapshot'] else None} for x in await records('option_local_plan')]
        drafts={x['basket_id']:checked(x['payload'],x['payload_hash']) for x in await records('option_local_draft')}
        baskets=[dict(x,_analysis_draft=drafts.get(x['basket_id'])) for x in baskets]
        rs = [checked(x['payload'],x['payload_hash']) for x in await records('option_local_round')]
        rounds = [x for x in rs if x['grant']['trade_date']==str(query.trade_date) and x['entry_request']['context']['environment']==query.environment]
        history=(await session.execute("""SELECT e.payload,e.payload_hash,e.sequence FROM option_local_event e
            JOIN option_local_round r ON r.round_id=JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.aggregate_id'))
            JOIN option_local_basket b ON b.basket_id=r.basket_id AND b.subject=e.subject
            WHERE e.subject=:subject AND r.trade_date=:day
            AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.event_type'))='round.state'
            ORDER BY e.sequence LIMIT 50001""",params)).mappings().all()
        require(len(history)<=50000,'FUNNEL_HISTORY_TOO_LARGE','Narrow the report before analysing this many state changes.')
        indexed={r['round_id']:r for r in rounds}
        for saved in history:
            event=checked(saved['payload'],saved['payload_hash'])
            if event['aggregate_id'] not in indexed:continue
            value=event['payload'];codes=set(value.get('reasons') or [])
            error=(value.get('local_observation') or {}).get('last_error')
            if error:codes.add(error)
            if codes:indexed[event['aggregate_id']].setdefault('_analysis_reason_events',[]).append(dict(sequence=saved['sequence'],at=event['event_time'],reason_codes=sorted(codes)))
        projections = {x['round_id']:{**checked(x['payload'],x['payload_hash']),
            'projection_source_as_of':utc_string(x['source_as_of'].replace(tzinfo=timezone.utc)) if x['source_as_of'] else None,
            'projection_source_error':x['last_error']} for x in await records('option_local_performance') if x['payload']}
        grants = [checked(x['payload'],x['payload_hash']) for x in await records('option_local_grant') if str(x['trade_date'])==str(query.trade_date)]
        now = utc_string(await repository.now(session))
    result = assemble_funnel(query,scope,baskets,plans,rounds,projections,grants,as_of=now)
    analysis = await latest_event(repository,subject,'analysis.result',scope_key(query))
    result['external_analysis'] = ({**analysis['payload'],'current':analysis['payload']['packet_hash']==result['packet_hash']} if analysis else None)
    return result


class AnalysisHypothesis(EvidenceModel):
    recommendations: list[str] = Field(default_factory=list,max_length=20)
    dimension: Literal['STRATEGY','ENTRY_TIMING','EXIT_DECISION','EXECUTION','TEST_DESIGN']
    conclusion: str = Field(min_length=1,max_length=2000)
    evidence_refs: list[Identifier] = Field(min_length=1,max_length=100)
    missing_evidence: list[str] = Field(max_length=30)


class SubmitFunnelAnalysis(FunnelQuery):
    period: Literal['DAY','WEEK','MONTH','YEAR']='DAY'
    packet_hash: str = Field(pattern='^[0-9a-f]{64}$')
    hypotheses: list[AnalysisHypothesis] = Field(min_length=1,max_length=50)


async def submit_analysis(repository,subject,request,key):
    from .funnel_review import FunnelPeriodQuery,funnel_period_page,review_key
    current = await funnel_period_page(repository,subject,FunnelPeriodQuery(**request.model_dump(include={'trade_date','environment','scope_id','period'})))
    require(current['packet_hash']==request.packet_hash,'FUNNEL_EVIDENCE_CHANGED','Read the current evidence packet before analysis.')
    refs = {x['selection_id'] for x in current['items']} | {x['basket_id'] for x in current['items'] if x['basket_id']} | {r['round_id'] for x in current['items'] for r in x['rounds']}
    require(all(set(h.evidence_refs)<=refs for h in request.hypotheses),'FUNNEL_EVIDENCE_INVALID','Every hypothesis must cite owned scope evidence.')
    payload=dict(packet_hash=request.packet_hash,hypotheses=[x.model_dump() for x in request.hypotheses],status='EXTERNAL_UNVERIFIED',execution_authority=False)
    async with repository.sessions() as session:
        await session.execute("INSERT INTO option_local_event_cursor(subject,sequence) VALUES (:subject,0) ON DUPLICATE KEY UPDATE subject=subject",dict(subject=subject))
        await row(session,'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject FOR UPDATE',dict(subject=subject))
        prior=await row(session,"""SELECT payload,payload_hash FROM option_local_event WHERE subject=:subject
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))='analysis.result'
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.causation_command_id'))=:key LIMIT 1""",dict(subject=subject,key=key))
        if prior:
            event=checked(prior['payload'],prior['payload_hash'])
            require(event['aggregate_id']==review_key(request) and event['payload']==payload,'IDEMPOTENCY_CONFLICT','Analysis command changed.')
            return event
        previous=await latest_event(repository,subject,'analysis.result',review_key(request),session)
        if previous and previous['causation_command_id']==key:
            require(previous['payload']==payload,'IDEMPOTENCY_CONFLICT','Analysis command changed.')
            return previous
        return await repository.events.append(session,subject=subject,aggregate_type='OptionsAnalysisScope',aggregate_id=review_key(request),
            aggregate_version=previous['aggregate_version']+1 if previous else 1,target=None,event_type='analysis.result',command_id=key,payload=payload)
