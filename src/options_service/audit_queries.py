"""Bounded audit queries; detailed evidence is fetched only for a selected event."""
import base64
from datetime import datetime
from typing import Literal

from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .audit_labels import SEVERITIES, STRUCTURE_NAMES, audit_summary, diagnostic_details
from .queries import ListOptions, template_filter, validate_filters
from .repository import checked, row


class AuditQuery(ListOptions):
    limit: int = Field(default=10, ge=1, le=100)
    event_type: str | None = Field(default=None, min_length=1, max_length=128)
    aggregate_id: Identifier | None = None
    sort: Literal['severity', 'time'] = 'severity'
    direction: Literal['asc', 'desc'] = 'desc'
    severity: Literal['CRITICAL', 'ERROR', 'WARNING', 'INFO'] | None = None
    category: Literal['trading', 'orders', 'calendar', 'system'] | None = None
    strategy_template_id: Identifier | None = None
    basket_search: str | None = Field(default=None, max_length=100)


def extracted(source, path):
    return f"NULLIF(JSON_UNQUOTE(JSON_EXTRACT({source},'$.{path}')),'null')"


def audit_execution_target():
    # Runtime diagnostics deliberately omit duplicated account credentials;
    # scope them through the already owner-checked retained execution source.
    return """COALESCE(NULLIF(JSON_EXTRACT(e.payload,'$.execution_target'),'null'),
        JSON_EXTRACT(r.payload,'$.entry_request.context'),JSON_EXTRACT(p.payload,'$.spec.execution_target'),
        JSON_EXTRACT(d.payload,'$.spec.execution_target'))"""


def audit_projection():
    """No event/round payload or stacks are transferred to list consumers.

    Hash retained canonical text inside SQL so summary integrity checking does
    not require loading all detailed evidence. Detail verifies both hashes.
    """
    event = lambda path: extracted('e.payload', path)
    kind, identity = event('aggregate_type'), event('aggregate_id')
    joins = f"""LEFT JOIN option_local_grant g ON {kind}='EntryGrant' AND g.grant_id={identity}
            AND EXISTS (SELECT 1 FROM option_local_basket gb WHERE gb.basket_id=g.basket_id AND gb.subject=e.subject)
        LEFT JOIN option_local_control c ON c.control_id=CASE WHEN {kind}='LocalControl' THEN {identity}
            ELSE {event('payload.control_id')} END
            AND EXISTS (SELECT 1 FROM option_local_basket cb WHERE cb.basket_id=c.basket_id AND cb.subject=e.subject)
        LEFT JOIN option_local_round r ON r.round_id=COALESCE(CASE
            WHEN {kind} IN ('ExecutionRound','ExecutionResearch','Performance') THEN {identity}
            WHEN {kind}='LocalControl' THEN c.round_id ELSE NULL END,
            {event('payload.round_id')},{event('payload.receipt.round_id')})
            AND EXISTS (SELECT 1 FROM option_local_basket rb WHERE rb.basket_id=r.basket_id AND rb.subject=e.subject)
        LEFT JOIN option_local_basket b ON b.subject=e.subject AND b.basket_id=COALESCE(r.basket_id,g.basket_id,c.basket_id,
            CASE WHEN {kind}='LocalBasket' THEN {identity} ELSE NULL END,
            {event('payload.basket_id')},{event('payload.receipt.basket_id')})
        LEFT JOIN option_local_plan p ON p.basket_id=b.basket_id AND
            ((r.round_id IS NOT NULL AND p.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version'))
             OR (r.round_id IS NULL AND p.plan_id=COALESCE(g.plan_id,{event('payload.receipt.plan_id')},b.current_plan_id)))
        LEFT JOIN option_local_draft d ON d.basket_id=b.basket_id
        LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id"""
    frozen = "COALESCE(JSON_EXTRACT(r.payload,'$.entry_request.spec'),JSON_EXTRACT(p.payload,'$.spec'),JSON_EXTRACT(d.payload,'$.spec'))"
    selection = "JSON_EXTRACT(o.payload,'$.selection')"
    underlying = f"COALESCE({extracted(frozen,'legs[0].contract.underlying')},{extracted(selection,'underlying')})"
    pins = f"COALESCE(JSON_EXTRACT({frozen},'$.template_pins'),JSON_EXTRACT({selection},'$.template_pins'))"
    status = 'COALESCE('+','.join(event(path) for path in (
        'payload.state','payload.phase','payload.status','payload.receipt.state','payload.receipt.status','payload.grant.status'))+')'
    columns = ['e.sequence', 'e.payload_hash=SHA2(e.payload,256) AS event_valid']
    columns += [f'{event(key)} AS {key}' for key in ('event_id','event_type','event_time','aggregate_type','aggregate_id')]
    columns += ["CAST(JSON_EXTRACT(e.payload,'$.aggregate_version') AS UNSIGNED) AS aggregate_version",
        audit_execution_target()+" AS execution_target",
        'b.basket_id', 'r.round_id', 'r.round_no', 'p.plan_id', 'p.version AS plan_version',
        underlying+' AS underlying', pins+' AS template_pins', status+' AS status',
        extracted(selection,'structure')+' AS structure',
        f"COALESCE({extracted(frozen,'legs[0].contract.expiry')},{extracted(selection,'legs[0].contract.expiry')}) AS expiry",
        f"COALESCE(JSON_EXTRACT({frozen},'$.legs[*].contract.strike'),JSON_EXTRACT({selection},'$.legs[*].contract.strike')) AS strikes",
        f"COALESCE(JSON_EXTRACT({frozen},'$.legs[*].contract.right'),JSON_EXTRACT({selection},'$.legs[*].contract.right')) AS rights",
        "JSON_EXTRACT(e.payload,'$.payload.reasons') AS reason_codes",
        "JSON_EXTRACT(e.payload,'$.payload.protection_observation.health_reasons') AS health_reasons",
        event('payload.local_observation.last_error')+' AS last_error',
        event('payload.exception.code')+' AS exception_code',
        "JSON_TYPE(JSON_EXTRACT(e.payload,'$.payload.exception'))='OBJECT' AS has_exception",
        f"CAST(REPLACE(REPLACE({event('event_time')},'T',' '),'Z','') AS DATETIME(6)) AS sort_time",
        event('payload.protection.status')+' AS protection_status',
        event('payload.protection_observation.close_reason')+' AS close_reason',
        event('causation_command_id')+' AS causation_command_id',event('payload_hash')+' AS payload_hash']
    return joins, columns, pins, underlying, status


RANKED = """SELECT base.*,
    CASE WHEN status IN ('MANUAL_REQUIRED','EMERGENCY') OR protection_status IN ('MANUAL_REQUIRED','EMERGENCY')
        OR COALESCE(reason_codes,'') REGEXP 'ORDER_OVERFILLED|BROKER_TERMINAL_CONFLICT|GLOBAL_HALT' THEN 3
        WHEN status IN ('FAILED','ERROR','BLOCKED','REJECTED','QUARANTINED','CONFLICT') OR last_error IS NOT NULL
        OR exception_code IS NOT NULL OR has_exception=1 OR event_type='runtime.error' THEN 2
        WHEN COALESCE(JSON_LENGTH(reason_codes),0)>0 OR COALESCE(JSON_LENGTH(health_reasons),0)>0
        OR status IN ('REVIEW_PENDING','DEGRADED','UNKNOWN') THEN 1 ELSE 0 END AS severity_rank,
    CASE WHEN event_type='runtime.error' THEN 'system'
        WHEN COALESCE(close_reason,'') IN ('EXPIRY','EXPIRED','EXIT_DUE','TIME')
        OR event_type REGEXP 'expiry|lifecycle|delivery_close|carry|overnight'
        OR COALESCE(reason_codes,'') REGEXP 'EXPIRY|EXIT_DUE|ENTRY_DEADLINE|ENTRY_WINDOW' THEN 'calendar'
        WHEN event_type='performance.updated' OR aggregate_type='LocalControl'
        OR event_type REGEXP 'command[.](close|cancel|reprice|revise_prices|tighten)' THEN 'orders'
        WHEN aggregate_type IN ('ExecutionRound','LocalBasket','EntryGrant') THEN 'trading'
        ELSE 'system' END AS category FROM base"""


async def audit_basket_options(session, subject, query):
    """A bounded owner name directory, independent of the current log page."""
    spec = "COALESCE(JSON_EXTRACT(p.payload,'$.spec'),JSON_EXTRACT(d.payload,'$.spec'))"
    origin = "JSON_EXTRACT(o.payload,'$.selection')"
    fields = [
        'b.basket_id', 'b.created_at', extracted(origin,'structure')+' AS structure',
        f"COALESCE({extracted(spec,'legs[0].contract.underlying')},{extracted(origin,'underlying')}) AS underlying",
        f"COALESCE({extracted(spec,'legs[0].contract.expiry')},{extracted(origin,'legs[0].contract.expiry')}) AS expiry",
        f"COALESCE(JSON_EXTRACT({spec},'$.legs[*].contract.strike'),JSON_EXTRACT({origin},'$.legs[*].contract.strike')) AS strikes",
        f"COALESCE(JSON_EXTRACT({spec},'$.legs[*].contract.right'),JSON_EXTRACT({origin},'$.legs[*].contract.right')) AS rights"]
    base = 'SELECT '+','.join(fields)+''' FROM option_local_basket b
        LEFT JOIN option_local_plan p ON p.plan_id=b.current_plan_id AND p.basket_id=b.basket_id
        LEFT JOIN option_local_draft d ON d.basket_id=b.basket_id
        LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id WHERE b.subject=:subject'''
    sql, params = 'WITH choices AS ('+base+') SELECT * FROM choices', dict(subject=subject, selected=query.basket_id or '')
    if query.basket_search:
        params['search'] = query.basket_search
        names = [code for code, name in STRUCTURE_NAMES.items() if query.basket_search.casefold() in name.casefold()]
        clauses = ["LOCATE(:search,CONCAT_WS(' ',underlying,structure,expiry,strikes))>0", 'basket_id=:selected']
        for index, code in enumerate(names):
            key = 'structure_'+str(index)
            clauses.append('structure=:'+key)
            params[key] = code
        sql += ' WHERE ('+' OR '.join(clauses)+')'
    records = (await session.execute(sql+' ORDER BY (basket_id=:selected) DESC,created_at DESC,basket_id DESC LIMIT 101',params)).mappings().all()
    return [dict(id=item['basket_id'], name=audit_summary(item)['basket_name']) for item in records[:100]], len(records)>100


async def audit_page(repository, subject, query, *, include_trace=False):
    validate_filters(query)
    require(query.strategy_template_id is None or query.strategy_template_id in STRUCTURE_NAMES,
        'QUERY_STRATEGY_TEMPLATE_INVALID', 'Select a supported strategy structure.')
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit', 'basket_search'})
    scope = digest([subject, 'audit/v2', filters])
    conditions, params = ['e.subject=:subject', 'e.sequence<=:head'], dict(subject=subject, limit=query.limit + 1)
    joins, columns, pins, underlying, status = audit_projection()
    for name in ('event_type', 'aggregate_id'):
        if getattr(query, name) is not None:
            conditions.append(extracted('e.payload',name)+'=:'+name)
            params[name] = getattr(query, name)
    for name in ('broker', 'environment', 'account_id'):
        if filters[name] is not None:
            conditions.append(extracted(audit_execution_target(),name)+'=:'+name)
            params[name] = filters[name]
    for name, operator in (('from_date', '>='), ('to_date', '<=')):
        if filters[name] is not None:
            conditions.append(f"LEFT({extracted('e.payload','event_time')},10){operator}:{name}")
            params[name] = filters[name]
    for name, column in (('basket_id','b.basket_id'), ('plan_id','p.plan_id'), ('plan_version','p.version'),
            ('underlying',underlying), ('status',status)):
        if filters[name] is not None:
            conditions.append(column+'=:'+name)
            params[name] = filters[name]
    template_filter(query, pins, conditions, params)
    selected, position = [], None
    if query.severity:
        selected.append('severity_rank=:severity_rank')
        params['severity_rank'] = SEVERITIES[query.severity]
    if query.category:
        selected.append('category=:category')
        params['category'] = query.category
    if query.strategy_template_id:
        selected.append("COALESCE(structure,'UNKNOWN')=:strategy_template_id")
        params['strategy_template_id'] = query.strategy_template_id
    if query.cursor:
        try:
            position = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(position, dict) and set(position) == {'scope','sequence','head','rank','at'}
                and position['scope'] == scope and type(position['head']) is int
                and type(position['sequence']) is int and 0 < position['sequence'] <= position['head'] <= 2**53-1
                and type(position['rank']) is int and position['rank'] in SEVERITIES.values(),
                'QUERY_CURSOR_INVALID', 'Cursor belongs to another audit query.')
            at = datetime.fromisoformat(position['at'])
            require(at.tzinfo is None, 'QUERY_CURSOR_INVALID', 'Cursor time must be a UTC database value.')
        except (ValueError, TypeError, KeyError):
            require(False, 'QUERY_CURSOR_INVALID', 'Invalid audit cursor.')
        params.update(before=position['sequence'], rank=position['rank'], before_time=at)
        operator = '<' if query.direction == 'desc' else '>'
        selected.append(f'(severity_rank{operator}:rank OR (severity_rank=:rank AND sequence<:before))'
            if query.sort == 'severity' else f'(sort_time{operator}:before_time OR (sort_time=:before_time AND sequence{operator}:before))')
    order = f'severity_rank {query.direction.upper()},sequence DESC' if query.sort == 'severity' else f'sort_time {query.direction.upper()},sequence {query.direction.upper()}'
    async with repository.sessions() as session:
        if query.basket_id is not None:
            await repository.basket(session, query.basket_id, subject)
        head = await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject', params)
        params['head'] = position['head'] if position else (head['sequence'] if head else 0)
        base = 'SELECT '+','.join(columns)+' FROM option_local_event e '+joins+' WHERE '+' AND '.join(conditions)
        sql = 'WITH base AS ('+base+'), ranked AS ('+RANKED+') SELECT * FROM ranked'
        if selected:
            sql += ' WHERE '+' AND '.join(selected)
        records = (await session.execute(sql+' ORDER BY '+order+' LIMIT :limit', params)).mappings().all()
        basket_options, baskets_more = await audit_basket_options(session, subject, query)
        now = utc_string(await repository.now(session))
    items = []
    for record in records[:query.limit]:
        require(bool(record['event_valid']), 'LOCAL_STATE_CONFLICT', 'Retained Local evidence changed.')
        item = audit_summary(record)
        item['execution_target'] = strict_json_loads(record['execution_target']) if record['execution_target'] else None
        if not include_trace:
            for key in ('causation_command_id', 'payload_hash'):
                item.pop(key, None)
        items.append(item)
    next_cursor = None
    if len(records) > query.limit:
        last = records[query.limit - 1]
        next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, sequence=last['sequence'],
            rank=last['severity_rank'], head=params['head'], at=last['sort_time'].isoformat(timespec='microseconds')))).decode()
    return dict(items=items, next_cursor=next_cursor, as_of=now, projection_revision=head['sequence'] if head else 0,
        head_sequence=params['head'], sort=query.sort, direction=query.direction,
        filter_options=dict(baskets=basket_options, baskets_more=baskets_more,
            strategy_templates=[dict(id=identity,name=name) for identity,name in STRUCTURE_NAMES.items()]))


async def audit_detail(repository, subject, sequence):
    joins, columns, _, _, _ = audit_projection()
    async with repository.sessions() as session:
        saved = await row(session, 'SELECT * FROM option_local_event WHERE subject=:subject AND sequence=:sequence',
            dict(subject=subject, sequence=sequence))
        if saved is None:
            raise OptionDomainError('AUDIT_EVENT_NOT_FOUND', 'Audit event was not found.', status=404)
        event = checked(saved['payload'], saved['payload_hash'])
        require(event['payload_hash'] == digest(event['payload']), 'LOCAL_EVENT_CHANGED', 'Audit event payload changed.')
        base = 'SELECT '+','.join(columns)+' FROM option_local_event e '+joins+' WHERE e.subject=:subject AND e.sequence=:sequence'
        summary_record = await row(session,'WITH base AS ('+base+'), ranked AS ('+RANKED+') SELECT * FROM ranked',
            dict(subject=subject, sequence=sequence))
        summary = audit_summary(summary_record)
        summary.pop('payload_hash', None)
        summary.pop('causation_command_id', None)
        summary['execution_target'] = event.get('execution_target')
        sources, related, calendar = [('日志发生时', event['payload'])], {}, None
        # Selected event and owner basket authorize all retained detail reads.
        # No broker or downstream service is contacted by this endpoint.
        if summary.get('basket_id'):
            await repository.basket(session, summary['basket_id'], subject)
            if summary.get('round_id'):
                record = await row(session,'SELECT payload,payload_hash FROM option_local_round WHERE round_id=:id AND basket_id=:basket',
                    dict(id=summary['round_id'],basket=summary['basket_id']))
                if record:
                    related['round'] = checked(record['payload'],record['payload_hash'])
                    sources.append(('轮次最近一次保留记录',related['round']))
            control_id = event['aggregate_id'] if event['aggregate_type']=='LocalControl' else event['payload'].get('control_id')
            if control_id:
                record = await row(session,'SELECT payload,payload_hash FROM option_local_control WHERE control_id=:id AND basket_id=:basket',
                    dict(id=control_id,basket=summary['basket_id']))
                if record:
                    related['control'] = checked(record['payload'],record['payload_hash'])
                    sources.append(('交易操作最近一次保留记录',related['control']))
            spec = related.get('round',{}).get('entry_request',{}).get('spec')
            if not spec and summary.get('plan_id'):
                plan = await row(session,'SELECT payload,payload_hash FROM option_local_plan WHERE plan_id=:id AND basket_id=:basket',
                    dict(id=summary['plan_id'],basket=summary['basket_id']))
                if plan:
                    spec = checked(plan['payload'],plan['payload_hash']).get('spec')
            if spec:
                entry, exit_policy = spec.get('entry_policy',{}), spec.get('exit_policy',{})
                calendar = dict(entry_open=entry.get('valid_from'), entry_deadline=entry.get('entry_deadline'),
                    exit_due=exit_policy.get('due_at'), overnight=exit_policy.get('overnight'),
                    schedule=entry.get('schedule'), trade_date=entry.get('trade_date'),
                    expiry_dates=sorted({leg['contract']['expiry'] for leg in spec.get('legs',[])}))
    # Never attach today's failure to a historical success. Current retained
    # records are useful context but belong to a separately labelled diagnostic.
    diagnostics = diagnostic_details(sources[0])
    diagnostics['stack_unavailable_reason'] = None if diagnostics['stack_available'] else '此记录未保留异常堆栈；业务拒绝与状态提示不一定产生程序异常。'
    return dict(sequence=sequence, event=event, summary=summary, diagnostics=diagnostics,
        current_diagnostics=diagnostic_details(*sources[1:]), related=related, calendar=calendar)
